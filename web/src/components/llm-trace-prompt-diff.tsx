import { useMemo, useState } from "react";
import { AlertTriangle, CheckCircle2, Columns2, GitCompare, Rows2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import type { LlmTraceTurnDiffResponse } from "@/lib/api-llm-traces";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export interface LlmTracePromptDiffProps {
  diff: LlmTraceTurnDiffResponse;
  className?: string;
}

interface ParsedDiffLine {
  kind: "add" | "del" | "context" | "hunk";
  text: string;
}

function parsePromptDiffLines(raw: string): ParsedDiffLine[] {
  if (!raw.trim()) return [];
  return raw.split("\n").map((line) => {
    if (line.startsWith("@@")) return { kind: "hunk", text: line };
    if (line.startsWith("+") && !line.startsWith("+++")) return { kind: "add", text: line };
    if (line.startsWith("-") && !line.startsWith("---")) return { kind: "del", text: line };
    return { kind: "context", text: line };
  });
}

function formatSignedDelta(value: number): string {
  if (!Number.isFinite(value) || value === 0) return "0";
  return value > 0 ? `+${value.toLocaleString()}` : value.toLocaleString();
}

/**
 * Adjacent-Turn Prompt Diff comparing Turn N vs Turn N+1, highlighting
 * newly injected text, token bloat cause, and KV cache prefix break point.
 */
export function LlmTracePromptDiff({ diff, className }: LlmTracePromptDiffProps) {
  const { tx } = useWorkLocale();
  const [mode, setMode] = useState<"unified" | "split">("unified");

  const systemLines = useMemo(
    () => parsePromptDiffLines(diff.sections.system_diff),
    [diff.sections.system_diff],
  );

  const splitPairs = useMemo(() => {
    const left: ParsedDiffLine[] = [];
    const right: ParsedDiffLine[] = [];
    for (const line of systemLines) {
      if (line.kind === "del") {
        left.push(line);
      } else if (line.kind === "add") {
        right.push(line);
      } else {
        while (left.length < right.length) left.push({ kind: "context", text: "" });
        while (right.length < left.length) right.push({ kind: "context", text: "" });
        left.push(line);
        right.push(line);
      }
    }
    while (left.length < right.length) left.push({ kind: "context", text: "" });
    while (right.length < left.length) right.push({ kind: "context", text: "" });
    return left.map((l, idx) => ({ left: l, right: right[idx] }));
  }, [systemLines]);

  const hasToolChanges =
    diff.sections.tools_added.length > 0
    || diff.sections.tools_removed.length > 0
    || diff.sections.tools_modified.length > 0;

  return (
    <div
      data-trace-prompt-diff=""
      className={cn("flex flex-col gap-3 rounded-lg border border-border/80 bg-card/50 p-3 text-xs", className)}
    >
      {/* Header: Cache prefix status + mode switch */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <GitCompare className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span className="font-mono text-[11px] font-medium text-foreground">
            #{String(diff.base_request_id)} → #{String(diff.target_request_id)}
          </span>
          {diff.prefix_broken ? (
            <Badge variant="destructive" data-prefix-broken="true" className="gap-1 text-[10px]">
              <AlertTriangle className="h-2.5 w-2.5" aria-hidden="true" />
              <span>
                {tx(
                  `缓存前缀断裂 @ ${diff.first_diverged_section ?? "unknown"}${diff.first_diverged_index !== null ? `[${diff.first_diverged_index}]` : ""}`,
                  `Prefix broken @ ${diff.first_diverged_section ?? "unknown"}${diff.first_diverged_index !== null ? `[${diff.first_diverged_index}]` : ""}`,
                )}
              </span>
            </Badge>
          ) : (
            <Badge variant="success" data-prefix-broken="false" className="gap-1 text-[10px]">
              <CheckCircle2 className="h-2.5 w-2.5" aria-hidden="true" />
              <span>{tx("KV 缓存前缀保持连续", "KV Cache Prefix Preserved")}</span>
            </Badge>
          )}
        </div>

        <div
          role="group"
          aria-label={tx("Diff 显示模式", "Diff display mode")}
          className="inline-flex items-center rounded-md border border-border/80 bg-background/80 p-0.5"
        >
          <button
            type="button"
            data-prompt-diff-mode="unified"
            aria-pressed={mode === "unified"}
            onClick={() => setMode("unified")}
            className={cn(
              "inline-flex h-6 items-center gap-1 rounded px-2 text-[11px] transition-colors",
              mode === "unified" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
            )}
          >
            <Rows2 className="h-3 w-3" aria-hidden="true" />
            <span>{tx("统一", "Unified")}</span>
          </button>
          <button
            type="button"
            data-prompt-diff-mode="split"
            aria-pressed={mode === "split"}
            onClick={() => setMode("split")}
            className={cn(
              "inline-flex h-6 items-center gap-1 rounded px-2 text-[11px] transition-colors",
              mode === "split" ? "bg-primary/15 font-medium text-primary" : "text-muted-foreground hover:text-foreground",
            )}
          >
            <Columns2 className="h-3 w-3" aria-hidden="true" />
            <span>{tx("分栏", "Split")}</span>
          </button>
        </div>
      </div>

      {/* Token delta strip */}
      <div className="grid grid-cols-3 gap-2 rounded-md border border-border/70 bg-background/60 p-2 font-mono text-[11px] tabular-nums">
        <div>
          <span className="block text-[10px] text-muted-foreground">{tx("输入 Token 变化", "Input Δ")}</span>
          <span className={cn("font-semibold", diff.token_delta.input_delta > 0 ? "text-warning" : "text-foreground")}>
            {formatSignedDelta(diff.token_delta.input_delta)}
          </span>
        </div>
        <div>
          <span className="block text-[10px] text-muted-foreground">{tx("缓存读取变化", "Cache Read Δ")}</span>
          <span className={cn("font-semibold", diff.token_delta.cache_read_delta < 0 ? "text-destructive" : "text-success")}>
            {formatSignedDelta(diff.token_delta.cache_read_delta)}
          </span>
        </div>
        <div>
          <span className="block text-[10px] text-muted-foreground">{tx("缓存写入变化", "Cache Write Δ")}</span>
          <span className="font-semibold text-foreground">
            {formatSignedDelta(diff.token_delta.cache_write_delta)}
          </span>
        </div>
      </div>

      {diff.token_delta.estimated_bloat_cause && (
        <div className="rounded-md border border-warning/35 bg-warning/10 px-2.5 py-1.5 text-[11px] text-foreground">
          <span className="font-semibold text-warning">{tx("膨胀归因：", "Bloat cause: ")}</span>
          <span>{diff.token_delta.estimated_bloat_cause}</span>
        </div>
      )}

      {/* System prompt diff */}
      {systemLines.length > 0 && (
        <section className="space-y-1">
          <h4 className="text-[11px] font-semibold text-foreground">
            {tx("System Prompt 差异", "System Prompt Diff")}
          </h4>
          {mode === "unified" ? (
            <pre className="max-h-56 overflow-auto rounded-md border border-border/70 bg-background p-2 font-mono text-[11px] leading-relaxed">
              {systemLines.map((line, idx) => (
                <div
                  key={idx}
                  className={cn(
                    "whitespace-pre-wrap break-all px-1",
                    line.kind === "add" && "bg-success/15 text-success",
                    line.kind === "del" && "bg-destructive/15 text-destructive",
                    line.kind === "hunk" && "text-primary",
                  )}
                >
                  {line.text || " "}
                </div>
              ))}
            </pre>
          ) : (
            <div className="grid max-h-56 grid-cols-2 gap-px overflow-auto rounded-md border border-border/70 bg-border/60 font-mono text-[11px]">
              <div className="bg-background p-1.5">
                {splitPairs.map((pair, idx) => (
                  <div
                    key={idx}
                    className={cn(
                      "min-h-[1.25rem] whitespace-pre-wrap break-all px-1",
                      pair.left.kind === "del" && "bg-destructive/15 text-destructive",
                    )}
                  >
                    {pair.left.text || " "}
                  </div>
                ))}
              </div>
              <div className="bg-background p-1.5">
                {splitPairs.map((pair, idx) => (
                  <div
                    key={idx}
                    className={cn(
                      "min-h-[1.25rem] whitespace-pre-wrap break-all px-1",
                      pair.right.kind === "add" && "bg-success/15 text-success",
                    )}
                  >
                    {pair.right.text || " "}
                  </div>
                ))}
              </div>
            </div>
          )}
        </section>
      )}

      {/* Tools schema diff */}
      {hasToolChanges && (
        <section className="space-y-1">
          <h4 className="text-[11px] font-semibold text-foreground">
            {tx("工具 Schema 变更", "Tools Schema Changes")}
          </h4>
          <div className="flex flex-wrap gap-1.5">
            {diff.sections.tools_added.map((t) => (
              <Badge key={`+${t}`} variant="success" className="font-mono text-[10px]">
                +{t}
              </Badge>
            ))}
            {diff.sections.tools_removed.map((t) => (
              <Badge key={`-${t}`} variant="destructive" className="font-mono text-[10px]">
                -{t}
              </Badge>
            ))}
            {diff.sections.tools_modified.map((t) => (
              <Badge key={`~${t}`} variant="warning" className="font-mono text-[10px]">
                ~{t}
              </Badge>
            ))}
          </div>
        </section>
      )}

      {/* Messages delta */}
      <section className="space-y-1.5">
        <div className="flex items-center justify-between">
          <h4 className="text-[11px] font-semibold text-foreground">
            {tx("消息列表变化", "Messages Delta")}
          </h4>
          <Badge variant="outline" className="font-mono text-[10px] tabular-nums">
            {tx(
              `新增 ${diff.sections.messages_added_count} 条 · 修改 ${diff.sections.messages_mutated.length} 条`,
              `+${diff.sections.messages_added_count} added · ${diff.sections.messages_mutated.length} mutated`,
            )}
          </Badge>
        </div>

        {diff.sections.messages_mutated.length > 0 && (
          <div className="space-y-1.5">
            {diff.sections.messages_mutated.map((item) => (
              <div
                key={`${item.index}:${item.role}`}
                className="rounded-md border border-border/70 bg-background/80 p-2"
              >
                <div className="mb-1 flex items-center gap-1.5 font-mono text-[10px] text-muted-foreground">
                  <Badge variant="secondary" className="text-[10px]">
                    messages[{item.index}]
                  </Badge>
                  <span>{item.role}</span>
                </div>
                <pre className="max-h-32 overflow-auto whitespace-pre-wrap break-all font-mono text-[11px] text-foreground">
                  {item.summary_diff}
                </pre>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
