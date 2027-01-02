import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertCircle,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  FileCode2,
  GitCompare,
  Info,
  Loader2,
  RefreshCw,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  inspectSessionPrompt,
  type SessionPromptInspectResult,
  type SessionPromptSection,
} from "@/lib/api-sessions";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

type PromptTab = "system" | "first_user" | "diff";

export interface SessionPromptInspectorProps {
  sessionKey?: string | null;
  taskId?: string | null;
  workerId?: string | null;
  botId?: string | null;
  onOpenTrace?: (requestId?: number | null) => void;
  className?: string;
}

const DELIVERY_MODE_META: Record<
  string,
  { zh: string; en: string; tone: string }
> = {
  native_system_prompt: {
    zh: "原生 System Prompt",
    en: "Native System Prompt",
    tone: "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300",
  },
  append_system_prompt: {
    zh: "追加 System Prompt",
    en: "Append System Prompt",
    tone: "border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-300",
  },
  developer_instructions: {
    zh: "Developer Instructions",
    en: "Developer Instructions",
    tone: "border-indigo-500/40 bg-indigo-500/10 text-indigo-700 dark:text-indigo-300",
  },
  acp_patch_or_rules_file: {
    zh: "Patch / 规则文件注入",
    en: "Patch / Rules File",
    tone: "border-violet-500/40 bg-violet-500/10 text-violet-700 dark:text-violet-300",
  },
  first_user_prompt_prepend: {
    zh: "首轮 User Prompt 前置",
    en: "First User Prompt Prepend",
    tone: "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  },
  unknown: {
    zh: "通道未知",
    en: "Unknown Channel",
    tone: "border-border bg-muted/60 text-muted-foreground",
  },
};

function formatCompact(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

function CopyButton({
  text,
  label,
  copiedLabel,
  testId,
}: {
  text: string;
  label: string;
  copiedLabel: string;
  testId?: string;
}) {
  const [copied, setCopied] = useState(false);

  const handleCopy = useCallback(async () => {
    if (!text) return;
    try {
      await navigator.clipboard?.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Ignore clipboard failures in restricted environments
    }
  }, [text]);

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      data-copy-prompt={testId}
      onClick={() => void handleCopy()}
      disabled={!text}
      className="h-6 gap-1 px-2 text-[11px]"
    >
      {copied ? (
        <>
          <Check className="h-3 w-3 text-emerald-500" aria-hidden="true" />
          {copiedLabel}
        </>
      ) : (
        <>
          <Copy className="h-3 w-3" aria-hidden="true" />
          {label}
        </>
      )}
    </Button>
  );
}

function SectionCard({
  section,
  defaultOpen,
  tx,
}: {
  section: SessionPromptSection;
  defaultOpen: boolean;
  tx: (zh: string, en: string) => string;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const clampedPct = Math.max(0, Math.min(100, section.pct || 0));

  return (
    <section
      data-prompt-section={section.key}
      className="rounded-lg border border-border/75 bg-card/55"
    >
      <div className="flex items-center justify-between gap-2 px-2.5 py-2">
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
          <span className="truncate">{section.label}</span>
          <Badge variant="outline" className="shrink-0 font-mono text-[10px]">
            {section.key}
          </Badge>
        </button>
        <div className="flex shrink-0 items-center gap-2 text-[10px] text-muted-foreground tabular-nums">
          <span>
            {formatCompact(section.char_count)} {tx("字", "ch")} · ~{formatCompact(section.est_tokens)} tok ({clampedPct.toFixed(1)}%)
          </span>
          <CopyButton
            text={section.text}
            label={tx("复制", "Copy")}
            copiedLabel={tx("已复制", "Copied")}
            testId={`section-${section.key}`}
          />
        </div>
      </div>
      <div className="px-2.5 pb-1.5">
        <div className="h-1 w-full overflow-hidden rounded-full bg-muted">
          <div
            className="h-full rounded-full bg-primary/70 transition-all"
            style={{ width: `${Math.max(clampedPct, 2)}%` }}
          />
        </div>
      </div>
      {open && (
        <div className="border-t border-border/60 p-2.5">
          <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-md bg-background/85 p-2 font-mono text-[11px] leading-relaxed text-foreground">
            {section.text}
          </pre>
        </div>
      )}
    </section>
  );
}

export function SessionPromptInspector({
  sessionKey,
  taskId,
  workerId,
  botId,
  onOpenTrace,
  className,
}: SessionPromptInspectorProps) {
  const { tx } = useWorkLocale();
  const [selectedSessionKey, setSelectedSessionKey] = useState<string>(sessionKey ?? "");
  const [selectedWorkerId, setSelectedWorkerId] = useState<string>(workerId ?? "");
  const [selectedRevision, setSelectedRevision] = useState<number | undefined>(undefined);
  const [compareRevision, setCompareRevision] = useState<number | undefined>(undefined);
  const [activeTab, setActiveTab] = useState<PromptTab>("system");
  const [rawSystemView, setRawSystemView] = useState(false);

  const [data, setData] = useState<SessionPromptInspectResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadSeqRef = useRef(0);
  const manualAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    setSelectedSessionKey(sessionKey ?? "");
    setSelectedWorkerId(workerId ?? "");
    setSelectedRevision(undefined);
    setCompareRevision(undefined);
  }, [sessionKey, taskId, workerId, botId]);

  const load = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++loadSeqRef.current;
      let effectiveSignal = signal;
      if (!effectiveSignal) {
        manualAbortRef.current?.abort();
        const ctrl = new AbortController();
        manualAbortRef.current = ctrl;
        effectiveSignal = ctrl.signal;
      }
      setLoading(true);
      setError(null);
      try {
        const res = await inspectSessionPrompt(
          {
            session_key: selectedSessionKey || undefined,
            task_id: taskId || undefined,
            worker_id: selectedWorkerId || undefined,
            bot_id: botId || undefined,
            revision: selectedRevision,
            compare_revision: compareRevision,
          },
          effectiveSignal,
        );
        if (!effectiveSignal.aborted && seq === loadSeqRef.current) {
          setData(res);
          if (
            activeTab === "diff" &&
            compareRevision === undefined &&
            res.revisions.length > 1 &&
            res.session
          ) {
            const prev = [...res.revisions]
              .reverse()
              .find((r) => r.revision < res.session!.revision);
            if (prev) {
              setCompareRevision(prev.revision);
            }
          }
        }
      } catch (err) {
        if (!effectiveSignal.aborted && seq === loadSeqRef.current) {
          setError(errorText(err));
        }
      } finally {
        if (!effectiveSignal.aborted && seq === loadSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [selectedSessionKey, taskId, selectedWorkerId, botId, selectedRevision, compareRevision, activeTab],
  );

  useEffect(() => {
    manualAbortRef.current?.abort();
    manualAbortRef.current = null;
    const controller = new AbortController();
    void load(controller.signal);
    return () => {
      controller.abort();
      manualAbortRef.current?.abort();
      manualAbortRef.current = null;
    };
  }, [load]);

  const deliveryMeta = useMemo(() => {
    const mode = data?.session?.delivery_mode || "unknown";
    return DELIVERY_MODE_META[mode] || DELIVERY_MODE_META.unknown;
  }, [data?.session?.delivery_mode]);

  const hasRevisions = (data?.revisions.length ?? 0) > 1;
  const activeSessionKey = data?.session?.session_key ?? selectedSessionKey;

  const handleSelectSession = (nextKey: string) => {
    setSelectedSessionKey(nextKey);
    setSelectedWorkerId("");
    setSelectedRevision(undefined);
    setCompareRevision(undefined);
  };

  return (
    <div
      data-session-prompt-inspector=""
      className={cn("flex h-full flex-col gap-2.5 text-xs", className)}
    >
      {/* Top Toolbar: Session Switcher + Delivery Mode + Refresh */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/75 bg-background/70 p-2">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          {data && data.available_sessions.length > 0 && (
            <select
              aria-label={tx("切换会话", "Switch session")}
              data-prompt-session-select=""
              value={activeSessionKey}
              onChange={(e) => handleSelectSession(e.target.value)}
              className="h-7 max-w-[220px] truncate rounded-md border border-border bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              {data.available_sessions.map((s) => (
                <option key={s.session_key} value={s.session_key}>
                  {s.label}
                </option>
              ))}
            </select>
          )}

          {data?.session && (
            <>
              <span
                data-delivery-mode={data.session.delivery_mode}
                title={data.session.delivery_note}
                className={cn(
                  "inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10px] font-medium",
                  deliveryMeta.tone,
                )}
              >
                {tx(deliveryMeta.zh, deliveryMeta.en)}
              </span>
              {data.session.runtime_type && (
                <Badge variant="outline" className="font-mono text-[10px]">
                  {data.session.runtime_type}
                  {data.session.model ? ` · ${data.session.model}` : ""}
                </Badge>
              )}
              {data.source === "legacy_fallback" && (
                <Badge variant="secondary" className="text-[10px]">
                  {tx("历史回退", "Legacy Fallback")}
                </Badge>
              )}
            </>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1.5">
          {hasRevisions && data?.session && (
            <select
              aria-label={tx("选择版本", "Select revision")}
              data-prompt-revision-select=""
              value={selectedRevision ?? data.session.revision}
              onChange={(e) => {
                const nextRev = Number(e.target.value);
                setSelectedRevision(Number.isFinite(nextRev) ? nextRev : undefined);
              }}
              className="h-7 rounded-md border border-border bg-background px-1.5 font-mono text-[11px] text-foreground"
            >
              {data.revisions.map((r) => (
                <option key={r.revision} value={r.revision}>
                  rev {r.revision}
                </option>
              ))}
            </select>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => void load()}
            disabled={loading}
            aria-label={tx("刷新提示词快照", "Refresh prompt snapshot")}
            className="h-7 w-7 p-0"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
          </Button>
        </div>
      </div>

      {/* Trace Linkage / Honest Source Note */}
      {data && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/60 bg-muted/35 px-2.5 py-1.5 text-[11px] text-muted-foreground">
          <div className="flex min-w-0 items-center gap-1.5">
            <Info className="h-3.5 w-3.5 shrink-0 text-primary/80" aria-hidden="true" />
            <span className="truncate">
              {data.llmrec.request_count > 0
                ? tx(
                    `已捕获 Looper 源头提示词，同时关联 ${data.llmrec.request_count} 条底层 HTTP Trace。`,
                    `Source-captured Looper prompts shown; ${data.llmrec.request_count} matching HTTP trace(s) recorded.`,
                  )
                : tx(
                    "当前展示 Looper 源头捕获的提示词快照（该会话未经过 llmrec HTTP 代理，例如原生 OAuth/ACP CLI）。",
                    "Showing source-captured Looper prompts (no llmrec HTTP proxy traffic recorded for this session, e.g. native OAuth/ACP CLI).",
                  )}
            </span>
          </div>
          {data.llmrec.request_count > 0 && onOpenTrace && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-open-http-trace=""
              onClick={() => onOpenTrace(data.llmrec.latest_request_id)}
              className="h-6 shrink-0 gap-1 px-2 text-[11px]"
            >
              <Activity className="h-3 w-3" aria-hidden="true" />
              {tx("查看底层 HTTP Trace", "View HTTP Trace")}
            </Button>
          )}
        </div>
      )}

      {/* Sub-navigation Tabs */}
      <div
        role="tablist"
        aria-label={tx("提示词检查器视图", "Prompt inspector tabs")}
        className="flex items-center gap-1 rounded-lg border border-border/70 bg-background/80 p-0.5"
      >
        <button
          type="button"
          role="tab"
          data-prompt-tab="system"
          aria-selected={activeTab === "system"}
          onClick={() => setActiveTab("system")}
          className={cn(
            "flex-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors",
            activeTab === "system"
              ? "bg-primary/15 text-primary"
              : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
          )}
        >
          {tx("System Prompt", "System Prompt")}
          {data && data.system_prompt.char_count > 0 && (
            <span className="ml-1 font-mono text-[10px] opacity-80">
              (~{formatCompact(data.system_prompt.est_tokens)})
            </span>
          )}
        </button>
        <button
          type="button"
          role="tab"
          data-prompt-tab="first_user"
          aria-selected={activeTab === "first_user"}
          onClick={() => setActiveTab("first_user")}
          className={cn(
            "flex-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors",
            activeTab === "first_user"
              ? "bg-primary/15 text-primary"
              : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
          )}
        >
          {tx("First User Prompt", "First User Prompt")}
          {data && data.first_user_prompt.captured && (
            <span className="ml-1 font-mono text-[10px] opacity-80">
              (~{formatCompact(data.first_user_prompt.est_tokens)})
            </span>
          )}
        </button>
        {hasRevisions && (
          <button
            type="button"
            role="tab"
            data-prompt-tab="diff"
            aria-selected={activeTab === "diff"}
            onClick={() => {
              setActiveTab("diff");
              if (compareRevision === undefined && data?.session && data.revisions.length > 1) {
                const prev = [...data.revisions]
                  .reverse()
                  .find((r) => r.revision < data.session!.revision);
                if (prev) setCompareRevision(prev.revision);
              }
            }}
            className={cn(
              "flex items-center justify-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium transition-colors",
              activeTab === "diff"
                ? "bg-primary/15 text-primary"
                : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
            )}
          >
            <GitCompare className="h-3 w-3" aria-hidden="true" />
            {tx("版本对比", "Revision Diff")}
          </button>
        )}
      </div>

      {/* Main Content */}
      <div className="min-h-0 flex-1 overflow-y-auto pr-0.5">
        {loading && !data && (
          <div className="flex items-center justify-center gap-2 py-10 text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            <span>{tx("正在加载提示词快照…", "Loading prompt snapshot…")}</span>
          </div>
        )}

        {error && (
          <div
            data-prompt-inspector-error=""
            className="flex flex-col items-center gap-2 rounded-lg border border-destructive/40 bg-destructive/10 p-4 text-center text-destructive"
          >
            <AlertCircle className="h-4 w-4" aria-hidden="true" />
            <p className="text-xs">{error}</p>
            <Button type="button" variant="outline" size="sm" onClick={() => void load()} className="h-7 text-xs">
              {tx("重试", "Retry")}
            </Button>
          </div>
        )}

        {!error && data && data.source === "empty" && (
          <div
            data-prompt-inspector-empty=""
            className="rounded-lg border border-border/70 bg-background/60 p-6 text-center text-muted-foreground"
          >
            <FileCode2 className="mx-auto mb-2 h-5 w-5 opacity-70" aria-hidden="true" />
            <p className="font-medium text-foreground">
              {tx("尚未捕获该会话的提示词快照", "No prompt snapshot captured for this session yet")}
            </p>
            <p className="mt-1 text-[11px]">
              {tx(
                "发送首条消息或启动 Worker 回合后，Looper 将自动在源头记录 System Prompt 与 First User Prompt。",
                "Once the session starts its first turn, Looper automatically captures the System Prompt and Turn-1 User Prompt.",
              )}
            </p>
          </div>
        )}

        {!error && data && data.source !== "empty" && activeTab === "system" && (
          <div data-prompt-panel="system" className="space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
              <span className="tabular-nums">
                {tx("总计", "Total")}: {formatCompact(data.system_prompt.char_count)} {tx("字符", "chars")} · ~
                {formatCompact(data.system_prompt.est_tokens)} {tx("tokens", "tokens")} ·{" "}
                {data.system_prompt.sections.length} {tx("个分块", "sections")}
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  variant={rawSystemView ? "default" : "outline"}
                  size="sm"
                  data-toggle-raw-system=""
                  onClick={() => setRawSystemView((v) => !v)}
                  className="h-6 px-2 text-[11px]"
                >
                  {rawSystemView ? tx("按来源分块", "Chunked View") : tx("完整原文", "Full Raw Text")}
                </Button>
                <CopyButton
                  text={data.system_prompt.text}
                  label={tx("复制全文", "Copy All")}
                  copiedLabel={tx("已复制", "Copied")}
                  testId="system-full"
                />
              </div>
            </div>

            {rawSystemView ? (
              <pre
                data-system-prompt-raw=""
                className="max-h-[480px] overflow-auto whitespace-pre-wrap break-words rounded-lg border border-border/75 bg-background/85 p-3 font-mono text-[11px] leading-relaxed text-foreground"
              >
                {data.system_prompt.text}
              </pre>
            ) : (
              <div className="space-y-2">
                {data.system_prompt.sections.map((sec, idx) => (
                  <SectionCard key={`${sec.key}-${idx}`} section={sec} defaultOpen={idx === 0} tx={tx} />
                ))}
              </div>
            )}
          </div>
        )}

        {!error && data && data.source !== "empty" && activeTab === "first_user" && (
          <div data-prompt-panel="first_user" className="space-y-2.5">
            {data.first_user_prompt.captured ? (
              <>
                <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                  <span className="tabular-nums">
                    {tx("Turn-1 首条用户提示词", "Exact Turn-1 User Prompt")}:{" "}
                    {formatCompact(data.first_user_prompt.char_count)} {tx("字符", "chars")} · ~
                    {formatCompact(data.first_user_prompt.est_tokens)} tokens
                  </span>
                  <CopyButton
                    text={data.first_user_prompt.text}
                    label={tx("复制", "Copy")}
                    copiedLabel={tx("已复制", "Copied")}
                    testId="first-user"
                  />
                </div>
                <pre
                  data-first-user-prompt-text=""
                  className="max-h-[480px] overflow-auto whitespace-pre-wrap break-words rounded-lg border border-border/75 bg-background/85 p-3 font-mono text-[11px] leading-relaxed text-foreground"
                >
                  {data.first_user_prompt.text}
                </pre>
              </>
            ) : (
              <div className="rounded-lg border border-border/70 bg-background/60 p-5 text-center text-muted-foreground">
                {tx(
                  "该会话尚未捕获 Turn-1 User Prompt（可能是历史回退或仅记录了系统提示词）。",
                  "Turn-1 User Prompt was not captured for this session (legacy fallback or system-prompt-only record).",
                )}
              </div>
            )}
          </div>
        )}

        {!error && data && data.source !== "empty" && activeTab === "diff" && (
          <div data-prompt-panel="diff" className="space-y-2.5">
            <div className="flex items-center justify-between gap-2 text-[11px]">
              <span className="text-muted-foreground">
                {tx("对比基准版本", "Compare against revision")}:
              </span>
              <select
                aria-label={tx("对比版本", "Compare revision")}
                data-compare-revision-select=""
                value={compareRevision ?? ""}
                onChange={(e) => {
                  const v = Number(e.target.value);
                  setCompareRevision(Number.isFinite(v) ? v : undefined);
                }}
                className="h-7 rounded-md border border-border bg-background px-2 font-mono text-[11px] text-foreground"
              >
                {data.revisions.map((r) => (
                  <option key={r.revision} value={r.revision}>
                    rev {r.revision} ({formatCompact(r.system_prompt_char_count)} ch)
                  </option>
                ))}
              </select>
            </div>

            {data.diff ? (
              <>
                {data.diff.section_changes.length > 0 && (
                  <div className="flex flex-wrap gap-1.5">
                    {data.diff.section_changes.map((c) => (
                      <Badge
                        key={c.key}
                        variant="outline"
                        className={cn(
                          "font-mono text-[10px]",
                          c.status === "added" && "border-emerald-500/40 text-emerald-700 dark:text-emerald-300",
                          c.status === "removed" && "border-rose-500/40 text-rose-700 dark:text-rose-300",
                          c.status === "modified" && "border-amber-500/40 text-amber-700 dark:text-amber-300",
                        )}
                      >
                        {c.label}: {c.status} ({c.delta_chars >= 0 ? `+${c.delta_chars}` : c.delta_chars} ch)
                      </Badge>
                    ))}
                  </div>
                )}
                <pre
                  data-prompt-unified-diff=""
                  className="max-h-[420px] overflow-auto whitespace-pre-wrap break-words rounded-lg border border-border/75 bg-background/85 p-3 font-mono text-[11px] leading-relaxed text-foreground"
                >
                  {data.diff.unified_diff || tx("两个版本的 System Prompt 内容一致。", "No text differences between these revisions.")}
                </pre>
              </>
            ) : (
              <div className="rounded-lg border border-border/70 bg-background/60 p-4 text-center text-muted-foreground">
                {tx("请选择要对比的基准版本。", "Select a base revision to compare.")}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

export interface SessionPromptInspectorDrawerProps extends SessionPromptInspectorProps {
  open: boolean;
  onClose: () => void;
  title?: string;
}

export function SessionPromptInspectorDrawer({
  open,
  onClose,
  title,
  ...inspectorProps
}: SessionPromptInspectorDrawerProps) {
  const { tx } = useWorkLocale();
  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={title || tx("会话提示词检查器", "Session Prompt Inspector")}
      data-session-prompt-drawer=""
      className="fixed inset-0 z-50 flex justify-end bg-black/40 backdrop-blur-[1px]"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex h-full w-full max-w-2xl flex-col border-l border-border bg-card shadow-2xl">
        <div className="flex items-center justify-between gap-2 border-b border-border/75 px-4 py-3">
          <div className="flex items-center gap-2">
            <FileCode2 className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 className="text-sm font-semibold text-foreground">
              {title || tx("会话提示词检查器 (System & First User Prompt)", "Session Prompt Inspector")}
            </h2>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={onClose}
            aria-label={tx("关闭", "Close")}
            className="h-7 w-7 p-0"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </Button>
        </div>
        <div className="min-h-0 flex-1 overflow-hidden p-4">
          <SessionPromptInspector {...inspectorProps} />
        </div>
      </div>
    </div>
  );
}
