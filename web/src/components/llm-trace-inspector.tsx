import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertCircle,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Copy,
  GitCompare,
  Loader2,
  Maximize2,
  Minimize2,
  RefreshCw,
  Search,
  ShieldCheck,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { LlmTracePromptDiff } from "@/components/llm-trace-prompt-diff";
import { LlmTraceWaterfall } from "@/components/llm-trace-waterfall";
import {
  diffLlmTraceTurns,
  fetchLlmTraceRequestDetail,
  fetchLlmTraceWaterfall,
  isLlmTraceMissingPartError,
  isLlmTraceRecordMissingError,
  isLlmTracesUnavailableError,
  parseTraceRequestId,
  searchLlmTraces,
  type LlmTraceRequestDetail,
  type LlmTraceSearchItem,
  type LlmTraceTurnDiffResponse,
  type LlmTraceWaterfallResponse,
  type LlmTraceWaterfallSpan,
} from "@/lib/api-llm-traces";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { V1Error } from "@/lib/v1";

type TraceSubView = "waterfall" | "turn" | "diff";

export interface LlmTraceInspectorProps {
  taskId: string;
  initialRequestId?: string | number | null;
  expandable?: boolean;
  className?: string;
}

function stringifyBlock(block: unknown): string {
  if (typeof block === "string") return block;
  if (block && typeof block === "object" && "text" in block && typeof (block as { text?: unknown }).text === "string") {
    return (block as { text: string }).text;
  }
  try {
    return JSON.stringify(block, null, 2);
  } catch {
    return String(block);
  }
}

function formatCompactTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return "0";
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(2)}M`;
  if (tokens >= 1_000) return `${(tokens / 1_000).toFixed(1)}k`;
  return String(Math.round(tokens));
}

function CollapsibleSection({
  title,
  badge,
  defaultOpen = false,
  actions,
  children,
}: {
  title: string;
  badge?: string;
  defaultOpen?: boolean;
  actions?: React.ReactNode;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <section className="rounded-lg border border-border/75 bg-card/45">
      <div className="flex items-center justify-between gap-2 px-2.5 py-1.5">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left text-xs font-medium text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          {open ? (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          )}
          <span className="truncate">{title}</span>
          {badge && (
            <Badge variant="outline" className="font-mono text-[10px] tabular-nums">
              {badge}
            </Badge>
          )}
        </button>
        {actions}
      </div>
      {open && <div className="border-t border-border/60 p-2.5">{children}</div>}
    </section>
  );
}

/**
 * Magpie-inspired Raw LLM Trace Inspector:
 * - Multi-Worker Gantt Waterfall Timeline
 * - Per-Turn Structured Viewer (System Prompt, Tools Schema, Messages, Thinking, Raw JSON, Context Window & Cache bars)
 * - Adjacent-Turn Prompt Diff
 * - Full-Text Trace Search (PG FTS)
 * - Expandable Modal mode
 */
export function LlmTraceInspector({
  taskId,
  initialRequestId = null,
  expandable = true,
  className,
}: LlmTraceInspectorProps) {
  const { tx } = useWorkLocale();
  const parsedInitialRequestId = useMemo(
    () => parseTraceRequestId(initialRequestId),
    [initialRequestId],
  );
  const [expandedModal, setExpandedModal] = useState(false);
  const [subView, setSubView] = useState<TraceSubView>(parsedInitialRequestId !== null ? "turn" : "waterfall");

  // Waterfall state
  const [waterfall, setWaterfall] = useState<LlmTraceWaterfallResponse | null>(null);
  const [loadingWaterfall, setLoadingWaterfall] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [waterfallError, setWaterfallError] = useState("");

  // Search state
  const [searchQuery, setSearchQuery] = useState("");
  const [onlyErrors, setOnlyErrors] = useState(false);
  const [onlyCacheMiss, setOnlyCacheMiss] = useState(false);
  const [searching, setSearching] = useState(false);
  const [searchResults, setSearchResults] = useState<LlmTraceSearchItem[] | null>(null);
  const [searchError, setSearchError] = useState("");

  // Selected request detail
  const [selectedRequestId, setSelectedRequestId] = useState<number | null>(parsedInitialRequestId);
  const [detail, setDetail] = useState<LlmTraceRequestDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [copiedRaw, setCopiedRaw] = useState(false);

  // Adjacent-turn diff
  const [turnDiff, setTurnDiff] = useState<LlmTraceTurnDiffResponse | null>(null);
  const [loadingDiff, setLoadingDiff] = useState(false);
  const [diffError, setDiffError] = useState("");

  useEffect(() => {
    if (parsedInitialRequestId !== null) {
      setSelectedRequestId(parsedInitialRequestId);
      setSubView("turn");
      setDetailError("");
    } else if (initialRequestId !== null && initialRequestId !== undefined && String(initialRequestId).trim() !== "") {
      setSelectedRequestId(null);
      setSubView("waterfall");
      setDetailError(
        tx(
          `无效的 Trace 请求 ID：${String(initialRequestId)}，已返回瀑布图视图。`,
          `Invalid trace request ID: ${String(initialRequestId)}; returned to waterfall view.`,
        ),
      );
    }
  }, [initialRequestId, parsedInitialRequestId, tx]);

  const loadWaterfall = useCallback(async (signal?: AbortSignal) => {
    if (!taskId) return;
    setLoadingWaterfall(true);
    setWaterfallError("");
    try {
      const res = await fetchLlmTraceWaterfall({ task_id: taskId, include_subworkers: true, limit: 200 }, signal);
      if (signal?.aborted) return;
      setUnavailable(false);
      setWaterfall(res);
      setSelectedRequestId((prev) => {
        if (prev !== null && prev !== undefined) return prev;
        const firstSpan = res.lanes[0]?.spans[0];
        return firstSpan ? parseTraceRequestId(firstSpan.request_id) : null;
      });
    } catch (err) {
      if (signal?.aborted) return;
      if (isLlmTracesUnavailableError(err) || (err instanceof V1Error && err.status === 404)) {
        setUnavailable(true);
      } else {
        setWaterfallError(errorText(err));
      }
    } finally {
      if (!signal?.aborted) setLoadingWaterfall(false);
    }
  }, [taskId]);

  useEffect(() => {
    const ctrl = new AbortController();
    void loadWaterfall(ctrl.signal);
    return () => ctrl.abort();
  }, [loadWaterfall]);

  const loadRequestDetail = useCallback(async (requestId: string | number, signal?: AbortSignal) => {
    const numericId = parseTraceRequestId(requestId);
    if (numericId === null) {
      setDetail(null);
      setLoadingDetail(false);
      setDetailError(
        tx(
          `无效的 Trace 请求 ID：${String(requestId)}。`,
          `Invalid trace request ID: ${String(requestId)}.`,
        ),
      );
      return;
    }
    setLoadingDetail(true);
    setDetailError("");
    try {
      const res = await fetchLlmTraceRequestDetail({ request_id: numericId, include_raw_json: true }, signal);
      if (signal?.aborted) return;
      setDetail(res);
    } catch (err) {
      if (signal?.aborted) return;
      if (isLlmTracesUnavailableError(err)) {
        setUnavailable(true);
      } else if (isLlmTraceRecordMissingError(err)) {
        setDetail(null);
        setDetailError(
          tx(
            `未找到 Trace 请求 #${numericId}（记录可能已过期清理），请从瀑布图选择其他可用记录。`,
            `Trace request #${numericId} was not found (it may have expired). Select another span from the waterfall.`,
          ),
        );
      } else if (isLlmTraceMissingPartError(err)) {
        setDetail(null);
        setDetailError(
          tx(
            `Trace 请求 #${numericId} 缺少部分正文分块，无法完整拼装请求详情；仍可在瀑布图查看时间线元数据或选择其他记录。`,
            `Trace request #${numericId} is missing one or more stored body parts and cannot be reassembled; inspect timeline metadata in the waterfall or pick another span.`,
          ),
        );
      } else {
        setDetailError(errorText(err));
      }
    } finally {
      if (!signal?.aborted) setLoadingDetail(false);
    }
  }, [tx]);

  useEffect(() => {
    if (selectedRequestId === null || selectedRequestId === undefined || unavailable) return;
    const ctrl = new AbortController();
    void loadRequestDetail(selectedRequestId, ctrl.signal);
    return () => ctrl.abort();
  }, [selectedRequestId, unavailable, loadRequestDetail]);

  const runSearch = useCallback(async () => {
    if (!searchQuery.trim() && !onlyErrors && !onlyCacheMiss) {
      setSearchResults(null);
      setSearchError("");
      return;
    }
    setSearching(true);
    setSearchError("");
    try {
      const res = await searchLlmTraces({
        task_id: taskId,
        query: searchQuery.trim() || undefined,
        has_error: onlyErrors || undefined,
        cache_miss: onlyCacheMiss || undefined,
        limit: 30,
      });
      setSearchResults(res.items);
    } catch (err) {
      if (isLlmTracesUnavailableError(err)) {
        setUnavailable(true);
      } else {
        setSearchError(errorText(err));
      }
    } finally {
      setSearching(false);
    }
  }, [taskId, searchQuery, onlyErrors, onlyCacheMiss]);

  const loadAdjacentDiff = useCallback(async (baseId: string | number, targetId: string | number) => {
    setSubView("diff");
    setLoadingDiff(true);
    setDiffError("");
    try {
      const res = await diffLlmTraceTurns({ base_request_id: baseId, target_request_id: targetId });
      setTurnDiff(res);
    } catch (err) {
      setDiffError(errorText(err));
    } finally {
      setLoadingDiff(false);
    }
  }, []);

  const handleSelectSpan = (span: LlmTraceWaterfallSpan) => {
    const numericId = parseTraceRequestId(span.request_id);
    if (numericId !== null) {
      setSelectedRequestId(numericId);
      setSubView("turn");
    }
  };

  const handleCopyRaw = async () => {
    if (!detail) return;
    const payload = JSON.stringify(
      {
        request: detail.raw_request_json ?? {
          system: detail.system_blocks,
          tools: detail.tools_schema,
          messages: detail.messages,
        },
        response: detail.raw_response_json ?? {
          thinking: detail.thinking_blocks,
          content: detail.response_blocks,
          usage: detail.usage,
        },
      },
      null,
      2,
    );
    try {
      await navigator.clipboard.writeText(payload);
      setCopiedRaw(true);
      window.setTimeout(() => setCopiedRaw(false), 1800);
    } catch {
      // Clipboard unavailable in restricted context.
    }
  };

  const occupancyPct = useMemo(() => {
    if (!detail?.context_window) return null;
    return Math.max(0, Math.min(100, Math.round(detail.context_window.occupancy_ratio * 100)));
  }, [detail]);

  const cacheHitPct = useMemo(() => {
    if (!detail?.cache || detail.cache.hit_ratio === null || !Number.isFinite(detail.cache.hit_ratio)) {
      return null;
    }
    return Math.max(0, Math.min(100, Math.round(detail.cache.hit_ratio * 100)));
  }, [detail]);

  const body = (
    <div
      data-llm-trace-inspector={taskId}
      className={cn("flex h-full min-h-0 flex-col gap-2.5 overflow-hidden", className)}
    >
      {/* Top toolbar: sub-view switch + refresh + expand */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div
          role="tablist"
          aria-label={tx("LLM Trace 视图", "LLM Trace views")}
          className="inline-flex items-center rounded-md border border-border/80 bg-background/80 p-0.5"
        >
          {([
            { id: "waterfall", zh: "瀑布图", en: "Waterfall" },
            { id: "turn", zh: "单轮详情", en: "Turn" },
            { id: "diff", zh: "Prompt Diff", en: "Prompt Diff" },
          ] as const).map((tab) => (
            <button
              key={tab.id}
              type="button"
              role="tab"
              data-trace-subview={tab.id}
              aria-selected={subView === tab.id}
              onClick={() => setSubView(tab.id)}
              className={cn(
                "inline-flex h-6 items-center rounded px-2 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                subView === tab.id
                  ? "bg-primary/15 text-primary"
                  : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
              )}
            >
              {tx(tab.zh, tab.en)}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label={tx("刷新 Trace", "Refresh traces")}
            onClick={() => void loadWaterfall()}
            className="h-6 w-6 p-0"
          >
            <RefreshCw className={cn("h-3 w-3", loadingWaterfall && "animate-spin")} aria-hidden="true" />
          </Button>
          {expandable && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              data-trace-expand-toggle=""
              aria-label={expandedModal ? tx("退出全屏", "Exit modal") : tx("展开全屏检查器", "Expand trace modal")}
              onClick={() => setExpandedModal((v) => !v)}
              className="h-6 w-6 p-0"
            >
              {expandedModal ? <Minimize2 className="h-3 w-3" aria-hidden="true" /> : <Maximize2 className="h-3 w-3" aria-hidden="true" />}
            </Button>
          )}
        </div>
      </div>

      {/* Fail-closed unavailable notice */}
      {unavailable ? (
        <div
          data-trace-unavailable=""
          className="rounded-lg border border-border/80 bg-card/50 p-4 text-xs text-muted-foreground"
        >
          <p className="font-medium text-foreground">
            {tx("LLM Trace 检查器当前未启用", "LLM Trace Inspector is disabled")}
          </p>
          <p className="mt-1 leading-relaxed">
            {tx(
              "服务端未开启 workbench.trace_inspector.enabled 或尚未升级到 v2.20.1 后端契约。",
              "The server has workbench.trace_inspector.enabled turned off or does not expose /api/v1/llm_traces/* yet.",
            )}
          </p>
        </div>
      ) : (
        <>
          {/* Full-Text Search Bar */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void runSearch();
            }}
            className="flex shrink-0 flex-wrap items-center gap-1.5"
          >
            <div className="relative min-w-[140px] flex-1">
              <Search className="pointer-events-none absolute left-2 top-1/2 h-3 w-3 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
              <Input
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder={tx("全文搜索 Prompt / 工具 / 错误…", "Search prompts, tools, errors…")}
                aria-label={tx("搜索 LLM Trace", "Search LLM traces")}
                data-trace-search-input=""
                className="h-7 pl-7 pr-6 text-xs"
              />
              {searchQuery && (
                <button
                  type="button"
                  aria-label={tx("清空搜索", "Clear search")}
                  onClick={() => {
                    setSearchQuery("");
                    setSearchResults(null);
                  }}
                  className="absolute right-1.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>
            <button
              type="button"
              data-trace-filter-error=""
              aria-pressed={onlyErrors}
              onClick={() => setOnlyErrors((v) => !v)}
              className={cn(
                "inline-flex h-7 items-center rounded-md border px-2 text-[11px] transition-colors",
                onlyErrors
                  ? "border-destructive/50 bg-destructive/15 font-medium text-destructive"
                  : "border-border/80 bg-background text-muted-foreground hover:text-foreground",
              )}
            >
              {tx("仅错误", "Errors")}
            </button>
            <button
              type="button"
              data-trace-filter-cache-miss=""
              aria-pressed={onlyCacheMiss}
              onClick={() => setOnlyCacheMiss((v) => !v)}
              className={cn(
                "inline-flex h-7 items-center rounded-md border px-2 text-[11px] transition-colors",
                onlyCacheMiss
                  ? "border-warning/50 bg-warning/15 font-medium text-warning"
                  : "border-border/80 bg-background text-muted-foreground hover:text-foreground",
              )}
            >
              {tx("Cache Miss", "Cache Miss")}
            </button>
            <Button type="submit" size="sm" variant="outline" disabled={searching} className="h-7 px-2.5 text-[11px]">
              {searching ? <Loader2 className="h-3 w-3 animate-spin" /> : tx("检索", "Find")}
            </Button>
          </form>

          {searchError && (
            <p role="alert" className="shrink-0 text-xs text-destructive">{searchError}</p>
          )}

          {/* Search results drawer */}
          {searchResults !== null && (
            <div
              data-trace-search-results=""
              className="max-h-40 shrink-0 space-y-1 overflow-y-auto rounded-lg border border-border/80 bg-card/60 p-2"
            >
              <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                <span>
                  {tx(`命中 ${searchResults.length} 条记录`, `${searchResults.length} trace matches`)}
                </span>
                <button
                  type="button"
                  onClick={() => setSearchResults(null)}
                  className="text-[10px] hover:text-foreground"
                >
                  {tx("收起", "Close")}
                </button>
              </div>
              {searchResults.length === 0 ? (
                <p className="py-2 text-center text-[11px] text-muted-foreground">
                  {tx("没有匹配的 Trace 记录。", "No matching trace records.")}
                </p>
              ) : (
                searchResults.map((hit) => (
                  <button
                    key={String(hit.id)}
                    type="button"
                    data-trace-search-hit={String(hit.id)}
                    onClick={() => {
                      const parsed = parseTraceRequestId(hit.id);
                      if (parsed !== null) {
                        setSelectedRequestId(parsed);
                        setSubView("turn");
                      }
                    }}
                    className="flex w-full flex-col gap-0.5 rounded-md border border-transparent px-2 py-1 text-left text-[11px] transition-colors hover:border-border/70 hover:bg-accent/60"
                  >
                    <div className="flex items-center justify-between gap-2 font-mono">
                      <span className="truncate font-medium text-foreground">
                        #{String(hit.id)} · {hit.model}
                      </span>
                      <span className="shrink-0 text-[10px] text-muted-foreground tabular-nums">
                        {hit.duration_ms}ms
                      </span>
                    </div>
                    {hit.snippet && (
                      <p className="line-clamp-2 text-[10px] text-muted-foreground">{hit.snippet}</p>
                    )}
                  </button>
                ))
              )}
            </div>
          )}

          {/* Main scrollable body */}
          <div className="min-h-0 flex-1 space-y-2.5 overflow-y-auto pr-0.5">
            {subView === "waterfall" && (
              <>
                {loadingWaterfall ? (
                  <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    <span>{tx("加载瀑布图…", "Loading waterfall…")}</span>
                  </div>
                ) : waterfallError ? (
                  <p role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive">
                    {waterfallError}
                  </p>
                ) : (
                  <LlmTraceWaterfall
                    lanes={waterfall?.lanes ?? []}
                    totalDurationMs={waterfall?.total_duration_ms ?? 0}
                    dedupStats={waterfall?.dedup_stats}
                    selectedRequestId={selectedRequestId}
                    onSelectSpan={handleSelectSpan}
                  />
                )}
              </>
            )}

            {subView === "turn" && (
              <>
                {loadingDetail ? (
                  <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    <span>{tx("加载请求详情…", "Loading request detail…")}</span>
                  </div>
                ) : detailError ? (
                  <div
                    role="alert"
                    data-trace-detail-error=""
                    className="space-y-2 rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive"
                  >
                    <p>{detailError}</p>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => setSubView("waterfall")}
                      className="h-6 px-2 text-[11px]"
                    >
                      {tx("返回瀑布图", "Back to Waterfall")}
                    </Button>
                  </div>
                ) : !detail ? (
                  <div className="flex flex-col items-center justify-center gap-1.5 rounded-lg border border-border/70 bg-card/40 py-8 text-xs text-muted-foreground">
                    <Activity className="h-4 w-4 opacity-70" aria-hidden="true" />
                    <p>{tx("在瀑布图或搜索结果中选择一轮请求查看详情。", "Select a span from the waterfall or search results to inspect.")}</p>
                  </div>
                ) : (
                  <div data-trace-turn-detail={String(detail.metadata.id)} className="space-y-2.5">
                    {/* Turn navigation + Diff vs Prev */}
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/75 bg-card/60 px-2.5 py-2 text-xs">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-mono font-semibold text-foreground">
                            #{String(detail.metadata.id)}
                          </span>
                          <Badge variant="outline" className="font-mono text-[10px]">
                            {detail.metadata.model}
                          </Badge>
                          {detail.metadata.error && (
                            <Badge variant="destructive" className="gap-1 text-[10px]">
                              <AlertCircle className="h-2.5 w-2.5" aria-hidden="true" />
                              {tx("失败", "Error")}
                            </Badge>
                          )}
                          {detail.body_sanitized && (
                            <span
                              className="inline-flex items-center gap-0.5 text-[10px] text-success"
                              title={tx("所有敏感凭据已落盘前脱敏", "Sanitized before storage")}
                            >
                              <ShieldCheck className="h-3 w-3" aria-hidden="true" />
                              {tx("已脱敏", "Sanitized")}
                            </span>
                          )}
                        </div>
                        <p className="mt-0.5 font-mono text-[10px] text-muted-foreground tabular-nums">
                          {detail.metadata.duration_ms}ms
                          {detail.metadata.ttfb_ms ? ` · TTFB ${detail.metadata.ttfb_ms}ms` : ""}
                          {" · "}in:{formatCompactTokens(detail.usage.input_tokens)} out:{formatCompactTokens(detail.usage.output_tokens)}
                        </p>
                      </div>

                      <div className="flex items-center gap-1">
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={!detail.prev_request_id}
                          onClick={() => {
                            const prevId = parseTraceRequestId(detail.prev_request_id);
                            if (prevId !== null) setSelectedRequestId(prevId);
                          }}
                          aria-label={tx("上一轮", "Previous turn")}
                          className="h-6 w-6 p-0"
                        >
                          <ChevronLeft className="h-3.5 w-3.5" />
                        </Button>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={!detail.next_request_id}
                          onClick={() => {
                            const nextId = parseTraceRequestId(detail.next_request_id);
                            if (nextId !== null) setSelectedRequestId(nextId);
                          }}
                          aria-label={tx("下一轮", "Next turn")}
                          className="h-6 w-6 p-0"
                        >
                          <ChevronRight className="h-3.5 w-3.5" />
                        </Button>
                        {detail.prev_request_id && (
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            data-trace-diff-prev=""
                            onClick={() => void loadAdjacentDiff(detail.prev_request_id!, detail.metadata.id)}
                            className="h-6 gap-1 px-2 text-[11px]"
                          >
                            <GitCompare className="h-3 w-3" aria-hidden="true" />
                            <span>{tx("对比上一轮", "Diff Prev")}</span>
                          </Button>
                        )}
                      </div>
                    </div>

                    {/* Context Window Occupancy & Cache Hit/Miss Bars */}
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      {detail.context_window && occupancyPct !== null && (
                        <div
                          data-trace-context-bar=""
                          className="rounded-lg border border-border/75 bg-card/45 p-2 text-[11px]"
                        >
                          <div className="flex items-center justify-between font-mono tabular-nums">
                            <span className="text-muted-foreground">{tx("上下文窗口", "Context Window")}</span>
                            <span className={cn("font-semibold", occupancyPct >= 85 ? "text-destructive" : occupancyPct >= 65 ? "text-warning" : "text-foreground")}>
                              {occupancyPct}% ({formatCompactTokens(detail.context_window.used_tokens)}/{formatCompactTokens(detail.context_window.max_tokens)})
                            </span>
                          </div>
                          <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-muted">
                            <div
                              style={{ width: `${occupancyPct}%` }}
                              className={cn(
                                "h-full rounded-full transition-all",
                                occupancyPct >= 85 ? "bg-destructive" : occupancyPct >= 65 ? "bg-warning" : "bg-primary",
                              )}
                            />
                          </div>
                        </div>
                      )}

                      <div
                        data-trace-cache-bar=""
                        className="rounded-lg border border-border/75 bg-card/45 p-2 text-[11px]"
                      >
                        <div className="flex items-center justify-between font-mono tabular-nums">
                          <span className="text-muted-foreground">{tx("Prompt 缓存", "Prompt Cache")}</span>
                          <Badge
                            variant={
                              detail.cache.status === "hit"
                                ? "success"
                                : detail.cache.status === "miss"
                                  ? "warning"
                                  : "outline"
                            }
                            className="text-[10px]"
                          >
                            {detail.cache.status.toUpperCase()}
                            {cacheHitPct !== null ? ` · ${cacheHitPct}%` : ""}
                          </Badge>
                        </div>
                        <p className="mt-1 font-mono text-[10px] text-muted-foreground tabular-nums">
                          {tx("读", "Read")}: {formatCompactTokens(detail.cache.read_tokens)} · {tx("写", "Write")}: {formatCompactTokens(detail.cache.write_tokens)}
                        </p>
                      </div>
                    </div>

                    {/* Structured collapsible sections */}
                    <CollapsibleSection
                      title={tx("System Prompt", "System Prompt")}
                      badge={`${detail.system_blocks.length}`}
                    >
                      <div className="space-y-1.5">
                        {detail.system_blocks.length === 0 ? (
                          <p className="text-[11px] text-muted-foreground">{tx("无 System Prompt 段落", "No system prompt blocks")}</p>
                        ) : (
                          detail.system_blocks.map((blk, i) => (
                            <pre key={i} className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded bg-background p-2 font-mono text-[11px]">
                              {stringifyBlock(blk)}
                            </pre>
                          ))
                        )}
                      </div>
                    </CollapsibleSection>

                    <CollapsibleSection
                      title={tx("Tools Schema", "Tools Schema")}
                      badge={`${detail.tools_schema.length}`}
                    >
                      {detail.tools_schema.length === 0 ? (
                        <p className="text-[11px] text-muted-foreground">{tx("未声明工具", "No tools declared")}</p>
                      ) : (
                        <div className="space-y-1.5">
                          {detail.tools_schema.map((tool, i) => (
                            <div key={`${tool.name}-${i}`} className="rounded border border-border/60 bg-background p-2">
                              <div className="font-mono text-[11px] font-semibold text-foreground">{tool.name}</div>
                              {tool.description && (
                                <p className="mt-0.5 text-[11px] text-muted-foreground">{tool.description}</p>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </CollapsibleSection>

                    <CollapsibleSection
                      title={tx("Messages", "Messages")}
                      badge={`${detail.messages.length}`}
                      defaultOpen
                    >
                      <div className="space-y-1.5">
                        {detail.messages.map((msg, idx) => (
                          <div key={idx} className="rounded border border-border/60 bg-background p-2">
                            <div className="mb-1 flex items-center gap-1.5">
                              <Badge variant="outline" className="font-mono text-[10px]">{msg.role}</Badge>
                              <span className="font-mono text-[10px] text-muted-foreground">#{idx}</span>
                            </div>
                            <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px]">
                              {typeof msg.content === "string" ? msg.content : JSON.stringify(msg.content, null, 2)}
                            </pre>
                          </div>
                        ))}
                      </div>
                    </CollapsibleSection>

                    {detail.thinking_blocks.length > 0 && (
                      <CollapsibleSection
                        title={tx("Thinking / 推理", "Thinking / Reasoning")}
                        badge={`${detail.thinking_blocks.length}`}
                      >
                        <div className="space-y-1.5">
                          {detail.thinking_blocks.map((blk, i) => (
                            <pre key={i} className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded bg-background p-2 font-mono text-[11px] text-muted-foreground">
                              {stringifyBlock(blk)}
                            </pre>
                          ))}
                        </div>
                      </CollapsibleSection>
                    )}

                    <CollapsibleSection
                      title={tx("Raw Response JSON", "Raw Response JSON")}
                      actions={
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          data-trace-copy-json=""
                          onClick={() => void handleCopyRaw()}
                          className="h-6 gap-1 px-1.5 text-[10px]"
                        >
                          {copiedRaw ? <Check className="h-3 w-3 text-success" /> : <Copy className="h-3 w-3" />}
                          <span>{copiedRaw ? tx("已复制", "Copied") : tx("复制 JSON", "Copy JSON")}</span>
                        </Button>
                      }
                    >
                      <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-all rounded bg-background p-2 font-mono text-[11px]">
                        {JSON.stringify(
                          detail.raw_response_json ?? {
                            response_blocks: detail.response_blocks,
                            usage: detail.usage,
                          },
                          null,
                          2,
                        )}
                      </pre>
                    </CollapsibleSection>
                  </div>
                )}
              </>
            )}

            {subView === "diff" && (
              <>
                {loadingDiff ? (
                  <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    <span>{tx("计算相邻轮次 Prompt Diff…", "Computing adjacent-turn Prompt Diff…")}</span>
                  </div>
                ) : diffError ? (
                  <p role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive">
                    {diffError}
                  </p>
                ) : turnDiff ? (
                  <LlmTracePromptDiff diff={turnDiff} />
                ) : (
                  <div className="flex flex-col items-center justify-center gap-2 rounded-lg border border-border/70 bg-card/40 p-6 text-center text-xs text-muted-foreground">
                    <GitCompare className="h-4 w-4 opacity-70" aria-hidden="true" />
                    <p>
                      {tx(
                        "在单轮详情中点击「对比上一轮」，对比相邻两轮 Prompt 与缓存前缀断点。",
                        "Open a turn and click Diff Prev to compare adjacent turns and locate cache prefix breaks.",
                      )}
                    </p>
                    {detail?.prev_request_id && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => void loadAdjacentDiff(detail.prev_request_id!, detail.metadata.id)}
                      >
                        {tx("对比当前与上一轮", "Compare Current vs Previous Turn")}
                      </Button>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        </>
      )}
    </div>
  );

  if (!expandedModal) {
    return body;
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={tx("Magpie LLM Trace 检查器", "Magpie LLM Trace Inspector")}
      data-trace-modal=""
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
    >
      <div className="flex h-[88dvh] w-full max-w-6xl flex-col overflow-hidden rounded-xl border border-border bg-background p-4 shadow-xl">
        <div className="mb-2 flex shrink-0 items-center justify-between border-b border-border/70 pb-2">
          <h2 className="text-sm font-semibold text-foreground">
            {tx("LLM Trace 检查器", "LLM Trace Inspector")}
          </h2>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => setExpandedModal(false)}
            aria-label={tx("关闭", "Close")}
            className="h-7 w-7 p-0"
          >
            <X className="h-4 w-4" />
          </Button>
        </div>
        <div className="min-h-0 flex-1 overflow-hidden">{body}</div>
      </div>
    </div>
  );
}
