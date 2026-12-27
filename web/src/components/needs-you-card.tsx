import { useMemo, useState } from "react";
import { AlertTriangle, Check, ChevronDown, Loader2, RefreshCw, Send, Sparkles, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  answerWorkItem,
  isVersionConflictError,
  type WorkItem,
  type WorkItemAnswerInput,
  type WorkItemAsk,
  type WorkItemLink,
} from "@/lib/api-work-items";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

export interface NeedsYouCardProps {
  item: WorkItem;
  links?: WorkItemLink[];
  onAnswered?: (updated: WorkItem, woke: boolean) => void;
  onReload?: () => void;
  className?: string;
}

interface AskDraft {
  selected: string[];
  freeText: string;
}

function initialDrafts(asks: readonly WorkItemAsk[]): Record<string, AskDraft> {
  const out: Record<string, AskDraft> = {};
  for (const ask of asks) {
    out[ask.id] = { selected: [], freeText: "" };
  }
  return out;
}

function isAskComplete(draft: AskDraft | undefined): boolean {
  if (!draft) return false;
  return draft.selected.length > 0 || draft.freeText.trim().length > 0;
}

/** Human-readable Needs You decision card with structured options, recommended badge, and optimistic locking. */
export function NeedsYouCard({ item, links = [], onAnswered, onReload, className }: NeedsYouCardProps) {
  const { tx } = useWorkLocale();
  const asks = item.asks ?? [];
  const [drafts, setDrafts] = useState<Record<string, AskDraft>>(() => initialDrafts(asks));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [versionConflict, setVersionConflict] = useState(false);

  const allComplete = useMemo(
    () => asks.length > 0 && asks.every((ask) => isAskComplete(drafts[ask.id])),
    [asks, drafts],
  );

  const toggleOption = (ask: WorkItemAsk, optionKey: string) => {
    setError(null);
    setDrafts((prev) => {
      const current = prev[ask.id] ?? { selected: [], freeText: "" };
      const multi = Boolean(ask.multi_select);
      let nextSelected: string[];
      if (multi) {
        nextSelected = current.selected.includes(optionKey)
          ? current.selected.filter((k) => k !== optionKey)
          : [...current.selected, optionKey];
      } else {
        nextSelected = current.selected[0] === optionKey ? [] : [optionKey];
      }
      return { ...prev, [ask.id]: { ...current, selected: nextSelected } };
    });
  };

  const updateFreeText = (askId: string, value: string) => {
    setError(null);
    setDrafts((prev) => {
      const current = prev[askId] ?? { selected: [], freeText: "" };
      return { ...prev, [askId]: { ...current, freeText: value } };
    });
  };

  const submitAnswers = async (payload: WorkItemAnswerInput[]) => {
    if (submitting) return;
    setSubmitting(true);
    setError(null);
    setVersionConflict(false);
    try {
      const res = await answerWorkItem(item.item_id, payload, {
        expected_version: item.version,
        via: "dashboard",
      });
      onAnswered?.(res.item, res.woke);
    } catch (err) {
      if (isVersionConflictError(err)) {
        setVersionConflict(true);
        setError(
          tx(
            "该事项已在别处更新，请刷新最新版本后再提交。",
            "This work item was updated elsewhere. Reload the latest version before submitting.",
          ),
        );
      } else {
        setError(errorText(err));
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmit = () => {
    if (!allComplete) return;
    const answers: WorkItemAnswerInput[] = asks.map((ask) => {
      const draft = drafts[ask.id] ?? { selected: [], freeText: "" };
      const entry: WorkItemAnswerInput = { ask_id: ask.id };
      if (draft.selected.length > 0) entry.selected = draft.selected;
      if (draft.freeText.trim()) entry.free_text = draft.freeText.trim();
      return entry;
    });
    void submitAnswers(answers);
  };

  const hasAllRecommended = asks.length > 0 && asks.every(
    (ask) =>
      typeof ask.recommended_index === "number"
      && ask.recommended_index >= 0
      && ask.recommended_index < (ask.options?.length ?? 0),
  );

  const handleQuickRecommended = () => {
    if (!hasAllRecommended) return;
    const answers: WorkItemAnswerInput[] = asks.map((ask) => ({
      ask_id: ask.id,
      selected: [ask.options[ask.recommended_index as number].key],
    }));
    void submitAnswers(answers);
  };

  const priorityTone =
    item.priority === "urgent"
      ? "border-destructive/40 bg-destructive/15 text-destructive"
      : item.priority === "high"
        ? "border-warning/40 bg-warning/15 text-warning"
        : "border-border bg-muted/50 text-muted-foreground";

  return (
    <article
      data-needs-you-card={item.item_id}
      className={cn(
        "rounded-lg border border-warning/35 bg-card p-3.5 text-card-foreground shadow-xs transition-colors",
        className,
      )}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <h3 className="break-words text-sm font-semibold leading-snug text-foreground">{item.title}</h3>
          {item.summary && (
            <p className="mt-1 break-words text-xs leading-relaxed text-muted-foreground">{item.summary}</p>
          )}
        </div>
        <Badge variant="outline" className={cn("shrink-0 text-[10px] font-medium", priorityTone)}>
          {item.priority === "urgent"
            ? tx("紧急", "Urgent")
            : item.priority === "high"
              ? tx("高优先级", "High")
              : item.priority === "low"
                ? tx("低优先级", "Low")
                : tx("常规", "Normal")}
        </Badge>
      </div>

      {error && (
        <div
          role="alert"
          className="mt-2.5 flex items-start gap-2 rounded-md border border-destructive/35 bg-destructive/10 px-2.5 py-2 text-xs text-destructive"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <div className="min-w-0 flex-1 space-y-1.5">
            <p className="break-words">{error}</p>
            {versionConflict && onReload && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={onReload}
                className="h-7 gap-1 px-2 text-xs pointer-coarse:min-h-11"
              >
                <RefreshCw className="h-3 w-3" aria-hidden="true" />
                {tx("刷新最新状态", "Reload latest")}
              </Button>
            )}
          </div>
          <button
            type="button"
            onClick={() => setError(null)}
            aria-label={tx("关闭提示", "Dismiss alert")}
            className="shrink-0 rounded p-0.5 text-destructive/80 hover:bg-destructive/15 hover:text-destructive focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      <div className="mt-3 space-y-3">
        {asks.map((ask, askIdx) => {
          const draft = drafts[ask.id] ?? { selected: [], freeText: "" };
          const multi = Boolean(ask.multi_select);
          const allowFreeText = ask.allow_free_text !== false;
          return (
            <fieldset key={ask.id} className="space-y-2 border-0 p-0">
              <legend className="block w-full break-words text-xs font-medium text-foreground">
                {asks.length > 1 ? `${askIdx + 1}. ` : ""}
                {ask.question}
                {multi && (
                  <span className="ml-1.5 text-[11px] font-normal text-muted-foreground">
                    ({tx("可多选", "Multi-select")})
                  </span>
                )}
              </legend>

              {ask.options.length > 0 && (
                <div
                  role={multi ? "group" : "radiogroup"}
                  aria-label={ask.question}
                  className="flex flex-col gap-1.5"
                >
                  {ask.options.map((opt, optIdx) => {
                    const isSelected = draft.selected.includes(opt.key);
                    const isRecommended =
                      typeof ask.recommended_index === "number" && ask.recommended_index === optIdx;
                    return (
                      <button
                        key={opt.key}
                        type="button"
                        role={multi ? "checkbox" : "radio"}
                        aria-checked={isSelected}
                        disabled={submitting}
                        onClick={() => toggleOption(ask, opt.key)}
                        data-ask-option={`${ask.id}:${opt.key}`}
                        className={cn(
                          "flex w-full items-start gap-2 rounded-md border px-2.5 py-2 text-left text-xs transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50 pointer-coarse:min-h-11",
                          isSelected
                            ? "border-primary bg-primary/12 text-foreground"
                            : isRecommended
                              ? "border-primary/40 bg-primary/5 text-foreground hover:bg-primary/10"
                              : "border-border bg-background text-foreground hover:bg-accent/60",
                        )}
                      >
                        <span
                          className={cn(
                            "mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center border transition-colors",
                            multi ? "rounded-xs" : "rounded-full",
                            isSelected
                              ? "border-primary bg-primary text-primary-foreground"
                              : "border-muted-foreground/45 bg-transparent",
                          )}
                          aria-hidden="true"
                        >
                          {isSelected && <Check className="h-2.5 w-2.5" />}
                        </span>
                        <span className="min-w-0 flex-1">
                          <span className="flex flex-wrap items-center gap-1.5">
                            <span className="break-words font-medium">{opt.label}</span>
                            {isRecommended && (
                              <Badge
                                variant="secondary"
                                className="h-4 gap-0.5 rounded-full bg-primary/15 px-1.5 text-[10px] font-medium text-primary"
                              >
                                <Sparkles className="h-2.5 w-2.5" aria-hidden="true" />
                                {tx("推荐", "Recommended")}
                              </Badge>
                            )}
                          </span>
                          {opt.description && (
                            <span className="mt-0.5 block break-words text-[11px] text-muted-foreground">
                              {opt.description}
                            </span>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}

              {allowFreeText && (
                <Input
                  type="text"
                  value={draft.freeText}
                  disabled={submitting}
                  onChange={(event) => updateFreeText(ask.id, event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.shiftKey && allComplete) {
                      event.preventDefault();
                      handleSubmit();
                    }
                  }}
                  placeholder={
                    ask.options.length > 0
                      ? tx("可选：补充说明或直接输入你的决定…", "Optional: add a note or type your decision…")
                      : tx("输入你的回复…", "Type your reply…")
                  }
                  aria-label={tx(`补充回复：${ask.question}`, `Reply for: ${ask.question}`)}
                  className="h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
                />
              )}
            </fieldset>
          );
        })}
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            disabled={!allComplete || submitting}
            onClick={handleSubmit}
            className="h-8 gap-1.5 px-3 text-xs pointer-coarse:min-h-11"
          >
            {submitting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Send className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            {tx("提交决定", "Submit decision")}
          </Button>
          {hasAllRecommended && !allComplete && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={submitting}
              onClick={handleQuickRecommended}
              className="h-8 gap-1 px-2.5 text-xs pointer-coarse:min-h-11"
            >
              <Sparkles className="h-3 w-3 text-primary" aria-hidden="true" />
              {tx("采用推荐并继续", "Accept recommended")}
            </Button>
          )}
        </div>
      </div>

      {/* Technical details collapsed by default to keep human decision cards noise-free */}
      <details className="mt-2.5 text-[11px] text-muted-foreground">
        <summary className="inline-flex cursor-pointer list-none items-center gap-1 select-none hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring">
          <ChevronDown className="h-3 w-3" aria-hidden="true" />
          {tx("技术详情与关联", "Technical details & links")}
        </summary>
        <div className="mt-1.5 space-y-1 rounded-md border border-border/70 bg-muted/30 p-2 font-mono text-[11px]">
          <div className="flex flex-wrap gap-x-3 gap-y-0.5">
            <span>id: {item.item_id}</span>
            <span>v{item.version}</span>
            {item.source_kind && (
              <span>
                source: {item.source_kind}
                {item.source_ref ? `/${item.source_ref}` : ""}
              </span>
            )}
          </div>
          {links.length > 0 && (
            <ul className="space-y-0.5 pt-1">
              {links.map((link) => (
                <li key={link.link_id} className="truncate">
                  {link.relation} · {link.target_kind}: {link.target_ref}
                </li>
              ))}
            </ul>
          )}
        </div>
      </details>
    </article>
  );
}
