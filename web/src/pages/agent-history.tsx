import { OutsideModeBadge } from "@/components/outside-mode-badge";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  Bot,
  Brain,
  ChevronDown,
  ChevronRight,
  Copy,
  Check,
  Library,
  Loader2,
  MessageSquare,
  Plug,
  RotateCcw,
  ScrollText,
  Shrink,
  Terminal,
  User,
  Wrench,
} from "lucide-react";
import { Markdown } from "@/components/markdown";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ContextUsagePanel } from "@/components/context-usage";
import { LlmRequestExport } from "@/components/llm-request-export";
import { cacheHit, formatHit, cacheHitTitle, CACHE_HIT_TITLE } from "@/lib/cache-hit";
import { resolveLocale, useLocale, type Locale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { cn, formatBytes } from "@/lib/utils";
import { compactionChange, formatTokens, formatUsd, runCostLabel } from "@/lib/usage";
import {
  fetchChatMessages,
  fetchLlmRecord,
  fetchLlmRecordEvents,
  fetchLlmRecords,
  fetchLlmRequests,
  fetchLlmRequest,
  fetchTaskActivity,
  runProfile,
  type ActivityEvent,
  type Compaction,
  type DbChatMessage,
  type LlmRecord,
  type LlmRecordSummary,
  type LlmRecordEvent,
  type LlmRequest,
  type LlmRequestRow,
  type ProjectInstructionFile,
  type PromptLayers,
  type RunRole,
  type RecordSource,
} from "@/lib/api";

// A run with no output for this long is flagged as possibly stuck.
const STUCK_AFTER_MS = 2 * 60 * 1000;
const POLL_MS = 2000;
const LONG_ARG = 200;

type Block = Record<string, unknown>;

function formatClock(iso: string | null) {
  if (!iso) return "--:--:--";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleTimeString([], { hour12: false });
}

function formatDateTime(iso: string | null, locale: Locale = resolveLocale()) {
  return iso ? new Date(iso).toLocaleString(locale === "zh" ? "zh-CN" : "en-US") : "-";
}

function formatMs(ms: number, locale: Locale = "en") {
  const sec = Math.max(0, Math.round(ms / 1000));
  if (locale === "zh") {
    if (sec < 60) return `${sec} 秒`;
    const min = Math.floor(sec / 60);
    return min < 60 ? `${min} 分 ${sec % 60} 秒` : `${Math.floor(min / 60)} 小时 ${min % 60} 分`;
  }
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  return min < 60 ? `${min}m ${sec % 60}s` : `${Math.floor(min / 60)}h ${min % 60}m`;
}

function agentRole(agentId: string) {
  if (agentId === "manager") return "Manager";
  if (agentId.startsWith("planner")) return "Planner";
  if (agentId.startsWith("reviewer")) return "Reviewer";
  if (agentId.startsWith("worker")) return "Worker";
  return "Agent";
}

const AGENT_ROLE_ZH: Record<string, string> = {
  Manager: "管家",
  Planner: "规划者",
  Reviewer: "评审者",
  Worker: "执行者",
  Processor: "处理器",
  Agent: "智能体",
};

function agentRoleDisplay(role: string, locale: Locale) {
  return locale === "zh" ? (AGENT_ROLE_ZH[role] ?? role) : role;
}

function shellQuote(arg: string) {
  return /^[A-Za-z0-9_\-./=:@%+,]+$/.test(arg) ? arg : `'${arg.replace(/'/g, `'\\''`)}'`;
}

/** Roles `runs.list` can filter by. A task role the Planner defined is not one of these. */
export const HISTORY_ROLES = ["manager", "planner", "worker", "reviewer", "processor"] as const;
export type HistoryRole = (typeof HISTORY_ROLES)[number];

export function isHistoryRole(role: string): role is HistoryRole {
  return (HISTORY_ROLES as readonly string[]).includes(role);
}

const HISTORY_ROLE_LABELS: Record<Locale, Record<HistoryRole, string>> = {
  en: {
    manager: "Manager",
    planner: "Planner",
    worker: "Worker",
    reviewer: "Reviewer",
    processor: "Processor",
  },
  zh: {
    manager: "管家",
    planner: "规划者",
    worker: "执行者",
    reviewer: "评审者",
    processor: "处理器",
  },
};

const RUN_STATUS_ZH: Record<string, string> = {
  completed: "已完成",
  running: "运行中",
  failed: "失败",
  interrupted: "已中断",
  cancelled: "已取消",
};

const COST_LABEL_ZH: Record<string, string> = {
  "provider price": "服务商价格",
  equivalent: "订阅等价",
};

/** Parse "#history/<agentId>?task=<taskId>" or "#history?role=<role>". An unknown role is no filter. */
export function parseHistoryRoute(sub: string, pageQuery = ""): {
  agentId: string;
  taskId: string | null;
  role: HistoryRole | null;
} {
  const [agentPart, subQuery = ""] = sub.split("?");
  const params = new URLSearchParams(pageQuery);
  new URLSearchParams(subQuery).forEach((value, key) => params.set(key, value));
  const requested = params.get("role") ?? "";
  return {
    agentId: decodeURIComponent(agentPart || ""),
    taskId: params.get("task"),
    role: isHistoryRole(requested) ? requested : null,
  };
}

/** The task router logs the Planner's progress reports as "planner". */
export function activityBelongsTo(ev: ActivityEvent, agentId: string) {
  const worker = ev.worker || "system";
  return worker === agentId || (agentId.startsWith("planner") && worker === "planner");
}

/** One agent's history, or, with no agent id, History filtered to a role (`#history?role=<role>`). */
export function historyHref(agentId: string, taskId?: string | null, role?: HistoryRole | null) {
  const params: string[] = [];
  if (taskId) params.push(`task=${encodeURIComponent(taskId)}`);
  if (role) params.push(`role=${encodeURIComponent(role)}`);
  const query = params.join("&");
  return `#history${agentId ? `/${encodeURIComponent(agentId)}` : ""}${query ? `?${query}` : ""}`;
}

/** How a run as a role its task's Planner defined is named wherever runs are listed: e.g. "fe_rd · work". */
export function runRoleLabel(role: RunRole) {
  return `${role.id} · ${role.kind}`;
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const { tx } = useLocale();
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      onClick={() => {
        navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        });
      }}
      className="flex items-center gap-1 rounded border border-border px-2 py-0.5 text-[11px] text-muted-foreground hover:text-foreground hover:bg-accent"
    >
      {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
      {copied ? tx("已复制", "Copied") : label}
    </button>
  );
}

function Collapsible({
  title,
  icon,
  children,
  defaultOpen = false,
  tone,
}: {
  title: React.ReactNode;
  icon?: React.ReactNode;
  children: React.ReactNode;
  defaultOpen?: boolean;
  tone?: "error";
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className={cn("rounded-md border", tone === "error" ? "border-destructive/40" : "border-border")}>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs hover:bg-accent/40"
      >
        {open ? <ChevronDown className="h-3 w-3 shrink-0" /> : <ChevronRight className="h-3 w-3 shrink-0" />}
        {icon}
        <span className={cn("min-w-0 truncate", tone === "error" && "text-destructive")}>{title}</span>
      </button>
      {open && <div className="border-t border-border px-3 py-2">{children}</div>}
    </div>
  );
}

function Pre({ text }: { text: string }) {
  return (
    <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-all font-mono text-[11px] leading-relaxed text-muted-foreground">
      {text}
    </pre>
  );
}

const ENCODING_GAP_EXPLANATION = {
  en: "The body was compressed in a way the recorder could not decode; the raw response text is kept when present.",
  zh: "请求或响应体采用了记录器无法解码的压缩格式；如有原始响应文本已保留。",
} as const;

const GAP_EXPLANATIONS: Record<Locale, Record<string, string>> = {
  en: {
    request_too_large: "The request body exceeded the recorder's size limit (16 MiB, or 64 KiB for other endpoints), so only its hash and size were kept.",
    response_too_large: "The response body exceeded 4 MiB; only usage, stop reason, stop sequence and status fields were kept when present.",
    body_encoding_unparsed: ENCODING_GAP_EXPLANATION.en,
    undecodable_encoding: ENCODING_GAP_EXPLANATION.en,
    unparsable_request: "The request body could not be parsed, so only its hash and size were kept.",
    unparsable_stream: "The response could not be assembled, so only raw text (up to 1,048,576 characters) was kept for its body.",
    rejected_by_database: "The database rejected the body; only the recording metadata was kept.",
  },
  zh: {
    request_too_large: "请求体超过了记录器的大小上限（16 MiB，其他端点为 64 KiB），因此仅保留了哈希和大小。",
    response_too_large: "响应体超过了 4 MiB；仅保留了用量、停止原因、停止序列和状态字段（如有）。",
    body_encoding_unparsed: ENCODING_GAP_EXPLANATION.zh,
    undecodable_encoding: ENCODING_GAP_EXPLANATION.zh,
    unparsable_request: "请求体无法解析，因此仅保留了哈希和大小。",
    unparsable_stream: "流式响应未能拼装完成，因此响应体仅保留原始文本（最多 1,048,576 字符）。",
    rejected_by_database: "数据库拒绝保存该正文，因此仅保留了记录元数据。",
  },
};

const objectOf = (value: unknown): Block => value && typeof value === "object" && !Array.isArray(value) ? value as Block : {};
const jsonText = (value: unknown) => typeof value === "string" ? value : JSON.stringify(value, null, 2) ?? "null";

/** Long blocks stay available in full, one expansion away. */
function RequestBlock({ value }: { value: unknown }) {
  const { tx } = useLocale();
  const block = objectOf(value);
  const text = block.type === "text" && typeof block.text === "string" ? block.text
    : block.type === "thinking" && typeof block.thinking === "string" ? block.thinking : jsonText(value);
  const label = String(block.type ?? "text");
  return text.length > 2000
    ? <Collapsible title={`${label} · ${text.length.toLocaleString()} ${tx("字符", "chars")}`}><Pre text={text} /></Collapsible>
    : <div className="space-y-1"><span className="text-xs text-muted-foreground">{label}</span><Pre text={text} /></div>;
}

function ContentBlocks({ value }: { value: unknown }) {
  return <div className="space-y-2">{(Array.isArray(value) ? value : [value]).map((block, i) => <RequestBlock key={i} value={block} />)}</div>;
}

function RequestHeaders({ title, headers }: { title: string; headers: Record<string, string> | null }) {
  return <Collapsible title={title}>
    <dl className="space-y-1 font-mono text-xs">
      {Object.entries(headers ?? {}).map(([name, value]) => <div key={name} className="flex flex-wrap gap-x-2">
        <dt>{name}:</dt><dd className={cn("break-all", value === "<redacted>" && "italic text-muted-foreground")}>{value}</dd>
      </div>)}
    </dl>
  </Collapsible>;
}

function RequestViewer({ id }: { id: number }) {
  const { locale, tx } = useLocale();
  const [request, setRequest] = useState<LlmRequest | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setRequest(null); setError("");
    fetchLlmRequest(id, controller.signal).then((value) => { if (!controller.signal.aborted) setRequest(value); })
      .catch((err) => { if (!controller.signal.aborted) setError(String(err)); });
    return () => controller.abort();
  }, [id, attempt]);
  if (error) {
    return (
      <div role="alert" className="text-xs text-destructive">
        {error} <button type="button" className="min-h-11 underline" onClick={() => setAttempt(attempt + 1)}>{tx("重试", "Retry")}</button>
      </div>
    );
  }
  if (!request) return <p role="status" className="text-xs text-muted-foreground">{tx("正在加载请求…", "Loading request…")}</p>;
  const body = objectOf(request.request_body), response = objectOf(request.response_body);
  const messages = Array.isArray(body.messages) ? body.messages : Array.isArray(body.input) ? body.input : [];
  const tools = Array.isArray(body.tools) ? body.tools : [];
  const system = body.system ?? body.instructions ?? messages.filter((m) => ["system", "developer"].includes(String(objectOf(m).role))).map((m) => objectOf(m).content);
  const systemText = (value: unknown): string => Array.isArray(value) ? value.map(systemText).join("\n\n") : typeof value === "string" ? value : typeof objectOf(value).text === "string" ? String(objectOf(value).text) : value == null ? "" : jsonText(value);
  const parameters = Object.fromEntries(Object.entries(body).filter(([key]) => !["system", "instructions", "tools", "messages", "input"].includes(key)));
  const choices = Array.isArray(response.choices) ? response.choices : [];
  const content = response.content ?? response.output ?? (choices.length ? choices.map((choice) => objectOf(choice).message) : request.response_body);
  const stop = response.stop_reason ?? response.status ?? choices.map((choice) => objectOf(choice).finish_reason);
  return <div className="space-y-3 rounded-md border border-border p-3" aria-label={tx(`模型请求 ${id}`, `Model request ${id}`)}>
    <h4 className="text-sm font-medium">{tx(`请求 · ${id}`, `Request · ${id}`)}</h4>
    <Collapsible title={tx("系统提示", "System")} defaultOpen><Pre text={systemText(system)} /></Collapsible>
    <Collapsible title={tx(`工具 · ${tools.length}`, `Tools · ${tools.length}`)} defaultOpen>
      <div className="space-y-2">{tools.map((tool, index) => <Collapsible key={index} title={String(objectOf(tool).name ?? objectOf(objectOf(tool).function).name ?? tx(`工具 ${index + 1}`, `Tool ${index + 1}`))}><Pre text={jsonText(tool)} /></Collapsible>)}</div>
    </Collapsible>
    <Collapsible title={tx(`消息 · ${messages.length}`, `Messages · ${messages.length}`)} defaultOpen>
      <div className="space-y-3">{messages.map((message, index) => {
        const item = objectOf(message);
        return <div key={index} className="space-y-2">
          {request.new_from_index === index && <p className="border-t border-primary pt-2 text-xs font-medium text-primary">{tx("本次请求新增", "New in this request")}</p>}
          <p className="text-xs font-medium">{String(item.role ?? item.type ?? tx(`消息 ${index + 1}`, `Message ${index + 1}`))}</p>
          <ContentBlocks value={item.content ?? message} />
          {item.tool_calls != null && <ContentBlocks value={item.tool_calls} />}
        </div>;
      })}
      </div>
    </Collapsible>
    {typeof body.input === "string" && <Collapsible title={tx("输入", "Input")} defaultOpen><Pre text={body.input} /></Collapsible>}
    {(!request.request_body || typeof request.request_body !== "object") && <Collapsible title={tx("已存请求体", "Stored body")} defaultOpen><Pre text={jsonText(request.request_body)} /></Collapsible>}
    <Collapsible title={tx("参数", "Parameters")}><Pre text={jsonText(parameters)} /></Collapsible>
    <Collapsible title={tx("已存请求 JSON", "Stored request JSON")}><Pre text={jsonText(request.request_body)} /></Collapsible>
    <RequestHeaders title={tx("请求头", "Headers")} headers={request.request_headers} />
    <h4 className="text-sm font-medium">{tx("响应", "Response")}</h4>
    <ContentBlocks value={content ?? request.response_body ?? request.response_raw} />
    <p className="break-all text-xs text-muted-foreground">{tx("停止原因：", "Stop reason: ")}{jsonText(stop)}</p>
    <Collapsible title={tx("用量", "Usage")}><Pre text={jsonText(request.usage ?? response.usage)} /></Collapsible>
    <Collapsible title={tx("已存响应 JSON", "Stored response JSON")}><Pre text={jsonText(request.response_body)} /></Collapsible>
    {request.response_raw !== null && <Collapsible title={tx("原始响应", "Raw response")}><Pre text={request.response_raw} /></Collapsible>}
    <RequestHeaders title={tx("响应头", "Response headers")} headers={request.response_headers} />
    <Collapsible title={tx("元信息", "Facts")} defaultOpen>
      {request.record_gap && (
        <p className="mb-2 text-xs text-destructive">
          {request.record_gap}: {GAP_EXPLANATIONS[locale][request.record_gap] ?? tx("记录器报告了采集缺口。", "The recorder reported a capture gap.")}
        </p>
      )}
      <Pre text={jsonText({ route_id: request.route.id, upstream_host: request.route.upstream_host,
        upstream_path: request.route.upstream_path, request_sha256: request.request_sha256,
        request_bytes: request.request_bytes, response_bytes: request.response_bytes,
        outcome: request.outcome, error: request.error, record_gap: request.record_gap,
        body_sanitized: request.body_sanitized })} />
    </Collapsible>
  </div>;
}

function RequestRow({ row, selected, onSelect }: { row: LlmRequestRow; selected: boolean; onSelect: () => void }) {
  const { tx } = useLocale();
  const hit = cacheHit(row.input_tokens, row.cache_read_tokens, row.cache_write_tokens);
  const reused = row.translation?.common_prefix_tokens;
  const previous = row.translation?.previous_prompt_tokens;
  const prefix = reused != null && previous != null && previous > 0 ? reused / previous : null;
  const ms = (value: number | null) => value === null ? "—" : `${value} ms`;
  return <button type="button" aria-expanded={selected} onClick={onSelect}
    className="flex min-h-11 w-full flex-wrap items-center gap-x-3 gap-y-2 rounded-md border border-border px-3 py-2 text-left text-xs hover:bg-accent/40 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring">
    <span className="font-mono tabular-nums">{formatClock(row.started_at)}</span>
    <span>{row.kind}</span><span className="break-all">{row.model ?? tx("未知模型", "unknown model")}</span>
    <Badge variant={row.outcome === "completed" && (row.status === null || row.status < 400) ? "success" : "destructive"}>{row.status ?? "—"} · {row.outcome}</Badge>
    <span>{tx("首字节", "TTFB")} {ms(row.ttfb_ms)}</span><span>{tx("耗时", "Duration")} {ms(row.duration_ms)}</span>
    <span className="font-mono" title={tx("输入 / 缓存读 / 缓存写 / 输出", "in / cache read / cache write / out")}>{[row.input_tokens, row.cache_read_tokens, row.cache_write_tokens, row.output_tokens].map((n) => n ?? "—").join(" / ")}</span>
    {hit !== null && <span title={CACHE_HIT_TITLE}>{tx("命中", "hit")} {formatHit(hit)}</span>}
    {prefix !== null && <span title={tx("相对上一次提示词（系统、工具、消息）未变化的前缀占比，按 4 字节/token 估算", "Unchanged prefix of the previous prompt (system, tools, messages), estimated at 4 bytes per token")}>{tx("前缀复用", "prefix reuse")} {formatHit(prefix)}</span>}
    {row.translation?.usage_missing && <Badge variant="destructive">{tx("无用量", "no usage")}</Badge>}
    {row.record_gap && <Badge variant="destructive">{row.record_gap}</Badge>}
    <span className="text-muted-foreground">
      {tx("请求", "Request")} {formatBytes(row.request_bytes)} · {tx("响应", "Response")} {row.response_bytes === null ? "—" : formatBytes(row.response_bytes)}
    </span>
  </button>;
}

/** Mounted only inside an open run; fetch every route and stop polling as soon as the run ends. */
function ModelRequests({ record }: { record: RunRecord }) {
  const { tx } = useLocale();
  const [rows, setRows] = useState<LlmRequestRow[]>([]);
  const [between, setBetween] = useState<LlmRequestRow[]>([]);
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  const state = record.metadata?.llmrec?.state;
  useEffect(() => {
    if (!state || state === "skipped" || state === "bypassed") return;
    const controller = new AbortController();
    let pending = false;
    const all = async (betweenTurns: boolean) => {
      const result: LlmRequestRow[] = [];
      let before: number | undefined;
      while (true) {
        const page = await fetchLlmRequests({ record_id: record.id, ...(betweenTurns ? { between_turns: true } : {}),
          limit: 500, ...(before === undefined ? {} : { before_id: before }) }, controller.signal);
        result.push(...page);
        if (page.length < 500) break;
        const next = Math.min(...page.map((row) => row.id));
        if (before !== undefined && next >= before) throw new Error("The request cursor did not advance.");
        before = next;
      }
      // Millisecond timestamps alone lose PostgreSQL's microsecond ordering.
      const fraction = (iso: string) => Number(`0.${iso.match(/\.(\d+)/)?.[1] ?? "0"}`);
      return result.sort((a, b) => Date.parse(a.started_at) - Date.parse(b.started_at)
        || fraction(a.started_at) - fraction(b.started_at) || a.id - b.id);
    };
    const load = async () => {
      if (pending) return;
      pending = true;
      try {
        const [turnRows, afterRows] = await Promise.all([all(false), all(true)]);
        if (!controller.signal.aborted) { setRows(turnRows); setBetween(afterRows); setError(""); }
      } catch (err) { if (!controller.signal.aborted) setError(String(err)); }
      finally { pending = false; if (!controller.signal.aborted) setLoading(false); }
    };
    void load();
    const stop = record.status === "running"
      ? startRealtimeTopic(["task.changed", "task.activity", "system.changed"], () => load(), {
          immediate: false,
          fallbackPollMs: POLL_MS,
        })
      : undefined;
    return () => { controller.abort(); stop?.(); };
  }, [record.id, record.status, state, attempt]);
  if (!state) return null;
  if (state === "skipped" || state === "bypassed") {
    return (
      <p className="text-xs text-muted-foreground">
        {tx("未记录请求：", "Requests not recorded: ")}
        {record.metadata?.llmrec?.reason ?? tx("未知", "unknown")}
        {record.metadata?.llmrec?.detail ? ` (${record.metadata.llmrec.detail})` : ""}
      </p>
    );
  }
  const showRows = (requests: LlmRequestRow[]) => requests.map((row) => <div key={row.id} className="space-y-2">
    <RequestRow row={row} selected={selected === row.id} onSelect={() => setSelected(selected === row.id ? null : row.id)} />
    {selected === row.id && <RequestViewer key={row.id} id={row.id} />}
  </div>);
  return <section className="rounded-md border border-border" aria-label={tx("模型请求", "Model requests")}>
    <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
      <button type="button" aria-expanded={open} onClick={() => {
        if (!open) setAttempt(attempt + 1);
        setOpen(!open);
      }} className="flex min-h-11 items-center gap-2 text-xs">
        {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
        {tx("模型请求", "Model requests")} · {rows.length + between.length}
      </button>
      <LlmRequestExport filter={{ record_id: record.id }} label={tx("导出 JSONL", "Export JSONL")} />
    </div>
    {open && <div className="space-y-2 border-t border-border p-3">
      {error && <p role="alert" className="text-xs text-destructive">{error} <button type="button" className="min-h-11 underline" onClick={() => setAttempt(attempt + 1)}>{tx("重试", "Retry")}</button></p>}
      {loading && <p role="status" className="text-xs text-muted-foreground">{tx("正在加载请求…", "Loading requests…")}</p>}
      {!loading && !error && !rows.length && !between.length && <p className="text-xs text-muted-foreground">{tx("未记录任何模型请求。", "No model requests recorded.")}</p>}
      {showRows(rows)}
      {!!between.length && <p className="border-t border-border pt-3 text-xs text-muted-foreground">{tx("本轮结束后", "After the turn ended")}</p>}
      {showRows(between)}
    </div>}
  </section>;
}

function LaunchCommand({ record }: { record: RunRecord }) {
  const { tx } = useLocale();
  const command = record.metadata?.command ?? [];
  const cwd = record.metadata?.cwd ?? "";
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  if (!command.length) {
    return <p className="text-xs text-muted-foreground">{tx("本次运行未记录启动命令。", "Launch command was not recorded for this run.")}</p>;
  }
  const full = `${cwd ? `cd ${shellQuote(cwd)} && ` : ""}${command.map(shellQuote).join(" ")}`;
  return (
    <div className="rounded-md border border-border bg-muted/30 p-3">
      <div className="mb-2 flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-medium">
          <Terminal className="h-3.5 w-3.5" /> {tx("启动命令", "Launch command")}
        </span>
        <CopyButton text={full} label={tx("复制", "Copy")} />
      </div>
      {cwd && <p className="mb-1 break-all font-mono text-[11px] text-muted-foreground">cwd: {cwd}</p>}
      <p className="font-mono text-[11px] leading-relaxed break-all">
        {command.map((arg, i) => {
          const long = arg.length > LONG_ARG;
          const shown = long && !expanded.has(i);
          // The appended system prompt (inline in older runs) also has its own section below.
          const note =
            command[i - 1] === "--append-system-prompt"
              ? tx("，见系统提示", ", see System prompt")
              : command[i - 1] === "--settings"
                ? tx("，隔离设置", ", isolation settings")
                : "";
          return (
            <span key={i}>
              {i > 0 && " "}
              {shown ? (
                <button
                  type="button"
                  onClick={() => setExpanded(new Set(expanded).add(i))}
                  className="rounded bg-primary/10 px-1 text-primary hover:bg-primary/20"
                  title={tx("显示完整参数", "Show the full argument")}
                >
                  {"<"}{arg.length} {tx("字符", "chars")}{note}{">"}
                </button>
              ) : long ? (
                <span className="whitespace-pre-wrap">{shellQuote(arg)}</span>
              ) : (
                shellQuote(arg)
              )}
            </span>
          );
        })}
      </p>
    </div>
  );
}

function shortSha(sha: string | null | undefined) {
  return sha ? sha.slice(0, 12) : "";
}

/** Current setting source labels. Historical wording comes from the record DTO. */
const SETTING_SOURCES: Record<Locale, Record<string, string>> = {
  en: {
    builtin: "built-in default",
    session: "chosen for this session (/profile)",
    profile: `the ${AGENT_PROFILE.name}'s default`,
    system: "shared defaults (Settings → Roles)",
    role: "role (Settings → Roles)",
    project: "project",
    role_project: "role in project",
    task: "task override",
    planner_task: "Planner's choice for the rest of the task",
    planner_step: "Planner's choice for this step",
    task_role: "role the Planner defined",
    manager: "Manager definition",
    ladder_strong: "escalation ladder strong profile",
  },
  zh: {
    builtin: "内置默认",
    session: "本次会话指定 (/profile)",
    profile: "智能体配置默认",
    system: "全局共享默认（设置 → 角色）",
    role: "角色配置（设置 → 角色）",
    project: "项目配置",
    role_project: "项目内角色配置",
    task: "任务覆盖",
    planner_task: "规划者为后续任务选定",
    planner_step: "规划者为本步骤选定",
    task_role: "规划者定义的任务角色",
    manager: "管家定义",
    ladder_strong: "升级阶梯强模型配置",
  },
};

export const sourceName = (source?: RecordSource | null, locale: Locale = resolveLocale()) =>
  source?.label ?? (source?.code ? SETTING_SOURCES[locale][source.code] ?? (locale === "zh" ? "未知" : "unknown") : (locale === "zh" ? "未知" : "unknown"));

/** One of the repository's instruction files the run was given, and how. */
function instructionFile(file: ProjectInstructionFile, locale: Locale) {
  if (locale === "zh") {
    if (file.delivery === "native") return `${file.path}（由运行时自行读取）`;
    if (file.error) return `${file.path}（未传入：${file.error}）`;
    const clipped = file.clipped_bytes ? `，已截断 ${file.clipped_bytes} 字节` : "";
    return `${file.path}（由 Looper 注入系统提示${clipped} · ${shortSha(file.sha256)}）`;
  }
  if (file.delivery === "native") return `${file.path} (read by the runtime)`;
  if (file.error) return `${file.path} (not given: ${file.error})`;
  const clipped = file.clipped_bytes ? `, ${file.clipped_bytes} bytes clipped` : "";
  return `${file.path} (added by Looper to the runtime's system prompt${clipped} · ${shortSha(file.sha256)})`;
}

/**
 * One line per layer, in prompt order: where the harness, role, project (and the repository's instruction files),
 * task and contract came from; then the Agent Profile and model the run asked for and the Settings environment
 * variables it got.
 */
function PromptLayerSummary({ layers, metadata }: { layers: PromptLayers; metadata: LlmRecord["metadata"] }) {
  const { locale, tx } = useLocale();
  const { harness, role, project, task, contract } = layers;
  const rows: [string, string][] = [];
  const sources = metadata?.presentation?.sources;
  if (harness) {
    rows.push([
      tx("约束层", "Harness"),
      [
        sourceName(sources?.harness, locale) + (harness.from_role ? tx(`（沿用 ${harness.from_role}）`, ` (the ${harness.from_role}'s)`) : ""),
        harness.project_id,
        shortSha(harness.sha256),
      ]
        .filter(Boolean)
        .join(" · "),
    ]);
  }
  if (role) {
    rows.push([
      tx("角色", "Role"),
      `${role.config_id} · ${role.recommended ? tx("推荐版", "recommended") : tx("已修改", "edited")} · ${shortSha(role.sha256)}`,
    ]);
  }
  rows.push([
    tx("项目", "Project"),
    project
      ? [
          project.id,
          project.background_sha256 ? `${tx("背景", "background")} ${shortSha(project.background_sha256)}` : tx("无背景", "no background"),
          project.updated_at ? `${tx("更新于", "updated")} ${formatDateTime(project.updated_at, locale)}` : "",
        ]
          .filter(Boolean)
          .join(" · ")
      : tx("无", "none"),
  ]);
  const instructions = metadata?.project_instructions;
  if (instructions) {
    rows.push([tx("仓库说明", "Instructions"), instructions.length ? instructions.map((f) => instructionFile(f, locale)).join(" · ") : tx("无", "none")]);
  }
  rows.push([
    tx("任务", "Task"),
    task
      ? [task.kind, [task.task_id, task.step_id].filter(Boolean).join(" / "), shortSha(task.sha256)].filter(Boolean).join(" · ")
      : tx("无", "none"),
  ]);
  if (contract) rows.push([tx("契约", "Contract"), `${contract.name} · ${shortSha(contract.sha256)}`]);
  const profile = runProfile({ metadata });
  if (profile) {
    rows.push([
      tx("智能体配置", AGENT_PROFILE.name),
      `${profile.name ?? tx("未知", "unknown")} · ${profile.runtime?.name ?? tx("未知运行时", "unknown runtime")} (${profile.runtime?.type ?? tx("未知", "unknown")}) · ${profile.provider?.name ?? tx("未知提供方", "unknown provider")} · ${sourceName(sources?.profile, locale)}`,
    ]);
  }
  const choice = metadata?.model_choice;
  if (choice) {
    rows.push([
      tx("模型", "Model"),
      [choice.model, sourceName(sources?.model, locale), choice.effort && `${tx("思考力度", "effort")} ${choice.effort}`]
        .filter(Boolean)
        .join(" · "),
    ]);
  }
  if (metadata?.env) {
    rows.push([tx("环境变量", "Env"), `${Object.keys(metadata.env.keys).join(", ")} · ${shortSha(metadata.env.sha256)}`]);
  }
  if (sources) {
    rows.push([
      tx("配置来源", "Sources"),
      `${tx("智能体配置", AGENT_PROFILE.name)} ${sourceName(sources.profile, locale)} · ${tx("思考力度", "effort")} ${sourceName(sources.effort, locale)} · ${tx("单次预算", "run cap")} ${sourceName(sources.run_budget_usd, locale)}`,
    ]);
  }
  return (
    <dl className="mb-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 font-mono text-[11px]">
      {rows.map(([name, value]) => (
        <div key={name} className="contents">
          <dt className="text-muted-foreground">{name}</dt>
          <dd className="min-w-0 break-all">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

/** The system prompt Looper supplied to the runtime for this run. */
function SystemPrompt({ record }: { record: RunRecord }) {
  const { tx } = useLocale();
  const metadata = record.metadata;
  const prompt = metadata?.presentation?.system_prompt;
  const text = prompt?.text;
  if (text == null) return null;
  const sha = prompt?.sha256;
  const layers = metadata?.prompt_layers;
  const replaced = prompt?.mode === "replace";
  return (
    <Collapsible
      icon={<ScrollText className="h-3 w-3" />}
      title={
        <span className="flex items-center gap-1.5">
          <span className="truncate">
            {tx("系统提示", "System prompt")} · {text.length} {tx("字符", "chars")}
            {sha ? ` · ${shortSha(sha)}` : tx(" · 哈希未知", " · hash unknown")}
            {prompt?.mode === "append" ? tx(" · 由 Looper 追加", " · appended by Looper") : !replaced ? tx(" · 模式未知", " · mode unknown") : ""}
          </span>
          {replaced && (
            <Badge
              variant="outline"
              className="shrink-0 py-0 text-[10px]"
              title={tx("本次运行中 Looper 替换了运行时的默认系统提示", "Looper replaced the runtime's default system prompt for this run")}
            >
              {tx("替换默认提示", "replaced default")}
            </Badge>
          )}
          {layers?.isolation && (
            <Badge
              variant="outline"
              className="shrink-0 py-0 text-[10px]"
              title={tx(
                `未加载操作者个人的 Claude Code 设置、记忆、钩子、插件或 MCP 服务（${layers.isolation}）`,
                `Ran without the operator's personal Claude Code settings, memory, hooks, plugins or MCP servers (${layers.isolation})`,
              )}
            >
              {tx("隔离运行", "isolated")}
            </Badge>
          )}
        </span>
      }
    >
      <PromptLayerSummary layers={layers ?? {}} metadata={metadata} />
      {sha && (
        <div className="mb-2 flex items-center gap-2">
          <span className="min-w-0 break-all font-mono text-[11px] text-muted-foreground">sha256 {sha}</span>
          <CopyButton text={sha} label={tx("复制", "Copy")} />
        </div>
      )}
      <p className="mb-2 text-[11px] text-muted-foreground">
        {replaced
          ? tx("Looper 用来替换运行时默认系统提示的内容。", "The prompt Looper used to replace the runtime's default system prompt.")
          : prompt?.mode === "append"
            ? tx("Looper 追加到运行时系统提示后的部分；不含运行时内置的系统提示。", "The part Looper appends to the runtime's system prompt; its built-in system prompt is not included.")
            : tx("已保存的系统提示；未知是替换还是追加到运行时默认提示。", "The stored prompt; whether it replaced or appended to the runtime default is unknown.")}
      </p>
      <Pre text={text} />
    </Collapsible>
  );
}

/** The normalized evidence of plugins and skills this run loaded. */
function LoadedLibrary({ record }: { record: RunRecord }) {
  const { locale, tx } = useLocale();
  const library = record.metadata?.presentation?.library;
  if (!library || (!library.items.length && !library.sha256 && !library.error && !library.project_error)) return null;
  const items = library.items;
  const named = (item: (typeof items)[number]) => ({
    name: `${item.kind === "skill" ? `${item.plugin ?? tx("未知插件", "unknown plugin")}:` : ""}${item.name ?? tx("未知", "unknown")}`,
    sha256: item.sha256,
  });
  const plugins = items.filter((item) => item.kind === "plugin").map(named);
  const skills = items.filter((item) => item.kind === "skill");
  const servers = items.filter((item) => item.kind === "mcp").map(named);
  const globalSkills = skills.filter((item) => item.scope === "global" || item.scope === "manager").map(named);
  const projectSkills = skills.filter((item) => item.scope === "project").map(named);
  const unknown = items.filter((item) => !item.kind || (item.kind === "skill" && !item.scope)).map(named);
  const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const summaryText = locale === "zh"
    ? `${plugins.length} 个插件，${skills.length} 个技能${servers.length ? `，${servers.length} 个 MCP 服务` : ""} · ${shortSha(library.sha256) || "哈希未知"}`
    : `${plural(plugins.length, "plugin")}, ${plural(skills.length, "skill")}${servers.length ? `, ${plural(servers.length, "MCP server")}` : ""} · ${shortSha(library.sha256) || "hash unknown"}`;
  const parts = [
    library && (library.error ? tx(`未加载：${library.error}`, `not loaded: ${library.error}`) : summaryText),
    library.project_error && tx(`项目技能未加载：${library.project_error}`, `project skills not loaded: ${library.project_error}`),
  ].filter(Boolean);
  const groups = [
    [tx("插件", "Plugins"), plugins],
    [tx("技能（全局）", "Skills (global)"), globalSkills],
    [tx("技能（项目）", "Skills (project)"), projectSkills],
    [tx("MCP 服务", "MCP servers"), servers],
    [tx("未知范围或类型", "Unknown scope or kind"), unknown],
  ] as const;
  return (
    <Collapsible
      icon={<Library className="h-3 w-3" />}
      title={`${tx("插件与技能", "Plugins & skills")} · ${parts.join(" · ")}`}
      tone={library.error || library.project_error ? "error" : undefined}
    >
      {library?.sha256 && (
        <div className="mb-2 flex items-center gap-2">
          <span className="min-w-0 break-all font-mono text-[11px] text-muted-foreground">library sha256 {library.sha256}</span>
          <CopyButton text={library.sha256} label={tx("复制", "Copy")} />
        </div>
      )}
      {groups.map(([name, group]) =>
        group.length ? (
          <div key={name} className="mb-2">
            <p className="mb-0.5 text-[11px] font-medium text-muted-foreground">{name}</p>
            <ul className="grid gap-x-4 gap-y-0.5 font-mono text-[11px] sm:grid-cols-2">
              {group.map((item) => (
                <li key={item.name} className="flex min-w-0 justify-between gap-2">
                  <span className="truncate" title={item.name}>{item.name}</span>
                  <span className="shrink-0 text-muted-foreground">{shortSha(item.sha256) || tx("哈希未知", "hash unknown")}</span>
                </li>
              ))}
            </ul>
          </div>
        ) : null,
      )}
    </Collapsible>
  );
}

/** One recorded catalog skip: a line the runtime wrote, or a name with its reason. */
function catalogSkipLine(item: unknown): string | null {
  if (typeof item === "string") return item.trim() ? item : null;
  if (!item || typeof item !== "object") return null;
  const row = item as { name?: unknown; reason?: unknown; item?: unknown; path?: unknown };
  const name = typeof row.name === "string" ? row.name : typeof row.item === "string" ? row.item : "";
  const path = typeof row.path === "string" && row.path ? `/${row.path}` : "";
  const reason = typeof row.reason === "string" ? row.reason : "";
  const label = `${name}${path}`;
  if (label && reason) return `${label}: ${reason}`;
  return label || reason || null;
}

/** Catalog entries this run's runtime left unloaded. Nothing when it recorded no skips. */
function RuntimeCatalogSkips({ record }: { record: RunRecord }) {
  const { tx } = useLocale();
  const skipped = record.metadata?.runtime_catalog?.skipped;
  if (!Array.isArray(skipped)) return null;
  const lines = skipped.map(catalogSkipLine).filter((line): line is string => line !== null);
  if (!lines.length) return null;
  return (
    <Collapsible icon={<Library className="h-3 w-3" />} title={`${tx("运行时目录跳过项", "Runtime catalog skips")} · ${lines.length}`} defaultOpen>
      <ul className="space-y-0.5 font-mono text-[11px]">
        {lines.map((line, index) => (
          <li key={`${index}-${line}`} className="break-all">{line}</li>
        ))}
      </ul>
    </Collapsible>
  );
}

function toolSummary(input: Block) {
  for (const key of ["command", "file_path", "pattern", "url", "description", "prompt"]) {
    const value = input[key];
    if (typeof value === "string" && value) return value.replace(/\s+/g, " ").slice(0, 160);
  }
  return "";
}

function resultText(content: unknown): string {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => (part && typeof part === "object" && "text" in part ? String((part as Block).text) : JSON.stringify(part)))
      .join("\n");
  }
  return JSON.stringify(content, null, 2);
}

function isThinkingProgress(event: Block) {
  return event.type === "system" && event.subtype === "thinking_tokens";
}

/** Events to show: consecutive thinking-progress rows collapse into one, keeping the latest count. */
function displayEvents(events: LlmRecordEvent[]): { item: LlmRecordEvent; startedAt: string }[] {
  const out: { item: LlmRecordEvent; startedAt: string }[] = [];
  for (const item of events) {
    const last = out[out.length - 1];
    if (last && isThinkingProgress(item.event) && isThinkingProgress(last.item.event)) {
      last.item = item;
    } else {
      out.push({ item, startedAt: item.created_at });
    }
  }
  return out;
}

function thinkingTokens(event: Block) {
  const n = event.estimated_tokens;
  return typeof n === "number" ? n.toLocaleString() : "?";
}

/** One muted line, optionally expandable to show detail. */
function EventLine({
  icon,
  text,
  tone,
  detail,
}: {
  icon: React.ReactNode;
  text: React.ReactNode;
  tone?: "error";
  detail?: string;
}) {
  const body = (
    <span className={cn("flex min-w-0 items-center gap-1.5 text-xs", tone === "error" ? "text-destructive" : "text-muted-foreground")}>
      {icon}
      <span className="min-w-0 truncate">{text}</span>
    </span>
  );
  if (!detail) return <div className="min-w-0 flex-1 py-0.5">{body}</div>;
  return (
    <div className="min-w-0 flex-1">
      <Collapsible title={body} tone={tone}>
        <Pre text={detail} />
      </Collapsible>
    </div>
  );
}

function EventView({ item, startedAt, live }: { item: LlmRecordEvent; startedAt?: string; live?: boolean }) {
  const { tx } = useLocale();
  const event = item.event;
  const type = event.type;
  const time = (
    <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">
      {formatClock(startedAt ?? item.created_at)}
    </span>
  );

  if (type === "system" && event.subtype === "init") {
    return (
      <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
        {time}
        <span>{tx("会话开始", "Session started")} · {String(event.model ?? tx("模型未知", "model ?"))} · {String(event.session_id ?? "")}</span>
      </div>
    );
  }
  if (isThinkingProgress(event)) {
    return (
      <div className="flex gap-2">
        {time}
        <EventLine
          icon={live ? <Loader2 className="h-3 w-3 animate-spin" /> : <Brain className="h-3 w-3" />}
          text={`${live ? tx("思考中…", "Thinking…") : tx("已思考", "Thought")} · ~${thinkingTokens(event)} tokens`}
        />
      </div>
    );
  }
  if (type === "system" && event.subtype === "compact_boundary") {
    const meta = (event.compact_metadata as Compaction | undefined) ?? {};
    return (
      <div className="flex gap-2">
        {time}
        <EventLine
          icon={<Shrink className="h-3 w-3" />}
          text={`${tx("上下文已压缩", "Context compacted")} (${String(meta.trigger ?? "?")}) · ${compactionChange(meta)}`}
          detail={JSON.stringify(meta, null, 2)}
        />
      </div>
    );
  }
  if (type === "system" && event.subtype === "status" && event.compact_result === "failed") {
    return (
      <div className="flex gap-2">
        {time}
        <EventLine
          icon={<Shrink className="h-3 w-3" />}
          text={`${tx("上下文压缩失败", "Context compaction failed")} · ${String(event.compact_error ?? tx("未提供原因", "no reason given"))}`}
          tone="error"
        />
      </div>
    );
  }
  if (type === "system" && (event.subtype === "hook_started" || event.subtype === "status")) {
    return null; // the hook's response line and the run itself say enough
  }
  if (type === "system" && event.subtype === "hook_response") {
    const failed = event.outcome !== "success" || (typeof event.exit_code === "number" && event.exit_code !== 0);
    const detail = ["output", "stdout", "stderr"]
      .filter((key) => typeof event[key] === "string" && event[key])
      .map((key) => `${key}:\n${String(event[key])}`)
      .join("\n\n");
    return (
      <div className="flex gap-2">
        {time}
        <EventLine
          icon={<Plug className="h-3 w-3" />}
          text={`${tx("钩子", "Hook")} ${String(event.hook_name ?? event.hook_event ?? "")} · ${String(event.outcome ?? "?")} (${tx("退出码", "exit")} ${String(event.exit_code ?? "?")})`}
          tone={failed ? "error" : undefined}
          detail={detail || undefined}
        />
      </div>
    );
  }
  if (type === "system" && event.subtype === "task_started") {
    return (
      <div className="flex gap-2">
        {time}
        <EventLine
          icon={<Terminal className="h-3 w-3" />}
          text={`${tx("后台任务已启动", "Background task started")} · ${String(event.description ?? event.task_id ?? "")} · ${String(event.task_type ?? "")}`}
        />
      </div>
    );
  }
  if (type === "system" && event.subtype === "task_notification") {
    return (
      <div className="flex gap-2">
        {time}
        <EventLine
          icon={<Terminal className="h-3 w-3" />}
          text={`${tx("后台任务", "Background task")} ${String(event.status ?? "")} · ${String(event.summary ?? event.task_id ?? "")}`}
          tone={event.status === "failed" ? "error" : undefined}
          detail={event.output_file ? `${tx("输出文件：", "output file: ")}${String(event.output_file)}` : undefined}
        />
      </div>
    );
  }
  if (type === "rate_limit_event") {
    const info = (event.rate_limit_info as Block | undefined) ?? {};
    const windows = (info.unifiedWindows as Record<string, Block> | undefined) ?? {};
    const usage = Object.entries(windows)
      .map(([name, w]) => `${name} ${Math.round(Number(w.utilization ?? 0) * 100)}%`)
      .join(", ");
    return (
      <div className="flex gap-2">
        {time}
        <EventLine
          icon={<AlertTriangle className="h-3 w-3" />}
          text={`${tx("速率限制", "Rate limit")} · ${String(info.status ?? "?")}${usage ? ` · ${tx(`已用 ${usage}`, `${usage} used`)}` : ""}`}
          tone={info.status && info.status !== "allowed" ? "error" : undefined}
          detail={JSON.stringify(info, null, 2)}
        />
      </div>
    );
  }
  if (type === "assistant") {
    const content = ((event.message as Block | undefined)?.content as Block[] | undefined) ?? [];
    return (
      <div className="flex gap-2">
        {time}
        <div className="min-w-0 flex-1 space-y-1.5">
          {content.map((block, i) => {
            if (block.type === "text") {
              return (
                <div key={i} className="rounded-lg bg-muted px-3 py-2 text-sm">
                  <Markdown>{String(block.text ?? "")}</Markdown>
                </div>
              );
            }
            if (block.type === "thinking") {
              const text = String(block.thinking ?? "");
              if (!text) return null; // not exposed; the thinking-progress line covers it
              return (
                <Collapsible key={i} icon={<Brain className="h-3 w-3" />} title={tx(`思考（${text.length} 字符）`, `Thinking (${text.length} chars)`)}>
                  <Pre text={text} />
                </Collapsible>
              );
            }
            if (block.type === "tool_use") {
              const input = (block.input as Block | undefined) ?? {};
              return (
                <Collapsible
                  key={i}
                  icon={<Wrench className="h-3 w-3 text-primary" />}
                  title={<><span className="font-medium">{String(block.name)}</span> <span className="text-muted-foreground">{toolSummary(input)}</span></>}
                >
                  <Pre text={JSON.stringify(input, null, 2)} />
                </Collapsible>
              );
            }
            return null;
          })}
        </div>
      </div>
    );
  }
  if (type === "user") {
    const content = ((event.message as Block | undefined)?.content as Block[] | string | undefined) ?? [];
    const blocks = Array.isArray(content) ? content : [{ type: "text", text: content }];
    return (
      <div className="flex gap-2">
        {time}
        <div className="min-w-0 flex-1 space-y-1.5">
          {blocks.map((block, i) => {
            if (block.type === "text" && typeof block.text === "string" && block.text) {
              // A user turn on stdin: the prompt, or a message passed on mid-run.
              const text = block.text;
              return text.length > 400 ? (
                <Collapsible key={i} icon={<User className="h-3 w-3" />} title={`${tx("用户输入", "User turn")} · ${text.length} ${tx("字符", "chars")} · ${text.slice(0, 80)}`}>
                  <Pre text={text} />
                </Collapsible>
              ) : (
                <div key={i} className="flex items-start gap-2 rounded-lg border border-primary/30 bg-primary/5 px-3 py-2 text-sm">
                  <User className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
                  <span className="whitespace-pre-wrap">{text}</span>
                </div>
              );
            }
            if (block.type !== "tool_result") return null;
            const text = resultText(block.content);
            const firstLine = text.split("\n").find((line) => line.trim()) ?? "";
            return (
              <Collapsible
                key={i}
                tone={block.is_error ? "error" : undefined}
                title={`${block.is_error ? tx("工具错误", "Tool error") : tx("工具结果", "Tool result")} · ${text.length} ${tx("字符", "chars")} · ${firstLine.slice(0, 120)}`}
              >
                <Pre text={text} />
              </Collapsible>
            );
          })}
        </div>
      </div>
    );
  }
  if (type === "result") {
    const ok = event.subtype === "success" && !event.is_error;
    // Claude's figure is its session's running total; the run's own cost is in the card's header.
    const cost = typeof event.total_cost_usd === "number"
      ? ` · ${tx("会话累计", "session total")} ${formatUsd(event.total_cost_usd)}`
      : "";
    return (
      <div className="flex gap-2">
        {time}
        <div className={cn("min-w-0 flex-1 rounded-md border px-3 py-2 text-xs", ok ? "border-success/40" : "border-destructive/40")}>
          <p className={cn("font-medium", ok ? "text-success" : "text-destructive")}>
            {tx("运行结束", "Run finished")} · {String(event.subtype)} · {String(event.num_turns ?? "?")} {tx("轮", "turns")}{cost}
          </p>
          {typeof event.result === "string" && event.result && <Pre text={event.result} />}
        </div>
      </div>
    );
  }
  return (
    <div className="flex gap-2">
      {time}
      <EventLine
        icon={<Bot className="h-3 w-3" />}
        text={`${String(type ?? tx("事件", "event"))}${event.subtype ? ` · ${String(event.subtype)}` : ""}`}
        detail={JSON.stringify(event, null, 2)}
      />
    </div>
  );
}

/** The run's own tokens (cache included), its context at the end, its compactions and its own cost. */
function RunUsage({ record }: { record: RunRecord }) {
  const { locale, tx } = useLocale();
  const hit = cacheHit(record.input_tokens, record.cache_read_tokens, record.cache_creation_tokens);
  const tokens: [string, number | null | undefined, string][] = [
    [tx("输入", "in"), record.input_tokens, tx("未缓存输入 token", "Uncached input tokens")],
    [tx("缓存读", "cache read"), record.cache_read_tokens, tx("从缓存读取的提示 token", "Prompt tokens read from the cache")],
    [tx("缓存写", "cache write"), record.cache_creation_tokens, tx("写入缓存的提示 token", "Prompt tokens written to the cache")],
    [tx("输出", "out"), record.output_tokens, tx("输出 token", "Output tokens")],
  ];
  const shown = tokens.filter(([, value]) => value != null);
  const compactions = record.compactions ?? [];
  const hasCacheCounts = record.input_tokens != null && record.cache_read_tokens != null && record.cache_creation_tokens != null;
  const hitTooltip = locale === "zh"
    ? (hasCacheCounts ? CACHE_HIT_TITLE : "该运行时未上报缓存用量")
    : cacheHitTitle(hasCacheCounts ? 1 : 0);
  const costLabelRaw = runCostLabel(record);
  const costLabelDisplay = locale === "zh" ? (COST_LABEL_ZH[costLabelRaw] ?? costLabelRaw) : costLabelRaw;
  return (
    <>
      {shown.length > 0 && (
        <span className="font-mono text-muted-foreground" title={tx("本次运行自身 token 用量", "This run's own tokens")}>
          {shown.map(([label, value, title], i) => (
            <span key={label} title={title}>
              {i > 0 && " · "}
              {formatTokens(value)} {label}
            </span>
          ))}
        </span>
      )}
      {record.status !== "running" && (
        <span className="font-mono text-muted-foreground" title={hitTooltip}>
          {tx("缓存命中", "cache hit")} {formatHit(hit)}
        </span>
      )}
      {record.context_tokens != null && (
        <span
          className="font-mono text-muted-foreground"
          title={tx("运行结束时的上下文规模：最后一次模型请求的提示大小", "Context at the end of the run: the prompt of its last model request")}
        >
          {tx("上下文", "ctx")} {formatTokens(record.context_tokens)}
        </span>
      )}
      {compactions.length > 0 && (
        <Badge
          variant="outline"
          className="py-0 text-[10px]"
          title={compactions.map((c) => `${c.trigger ?? "?"}: ${compactionChange(c)}`).join("\n")}
        >
          <Shrink className="mr-1 h-3 w-3" />
          {tx("已压缩", "compacted")}{compactions.length > 1 ? ` ×${compactions.length}` : ""}
        </Badge>
      )}
      {record.cost_usd != null && (
        <span
          className="font-mono text-muted-foreground"
          title={
            costLabelRaw === "equivalent"
              ? tx("本次运行自身费用：按 API 单价折算的订阅等价费用，并非实际支出", "This run's own cost: what the subscription's usage would cost at API prices, not money spent")
              : costLabelRaw
                ? tx("本次运行自身费用：按服务商单价根据 token 计算", "This run's own cost, from its tokens at the provider's prices")
                : tx("本次运行自身费用", "This run's own cost")
          }
        >
          {formatUsd(record.cost_usd)}
          {costLabelDisplay && <span className="ml-1 text-[10px]">{costLabelDisplay}</span>}
        </span>
      )}
      {record.cost_usd == null && record.cost_source === "provider_price" && record.status !== "running" && (
        <span className="font-mono text-[10px] text-muted-foreground" title={tx("该模型未配置单价，仅统计 token", "Its model has no price: tokens only")}>
          {tx("仅计 token", "tokens only")}
        </span>
      )}
    </>
  );
}

type RunRecord = LlmRecord | LlmRecordSummary;

/** A failed run's class and cause ("quota · usage limit"); null for a run without one. */
function failureLabel(record: Pick<RunRecord, "failure_class" | "failure_cause">): string | null {
  if (!record.failure_class) return null;
  return [record.failure_class, record.failure_cause?.replaceAll("_", " ")].filter(Boolean).join(" · ");
}

const FAILURE_MEANING: Record<Locale, Record<string, string>> = {
  en: {
    quota: "its account's limit was reached",
    transient: "a passing fault",
    environment: "something on this machine or account needs fixing",
    judgment: "needs a judgment",
  },
  zh: {
    quota: "账号额度已用尽",
    transient: "临时性故障",
    environment: "本机环境或账号配置需要修复",
    judgment: "需要人工判断",
  },
};

function FailureLine({ record }: { record: RunRecord }) {
  const { locale, tx } = useLocale();
  const label = failureLabel(record);
  if (!label || !record.failure_class) return null;
  const failure = record.metadata?.failure;
  return (
    <p className="text-xs text-muted-foreground">
      {tx("失败原因：", "Failure: ")}{label} ({FAILURE_MEANING[locale][record.failure_class]})
      {failure?.resets_at && <> · {tx("额度重置时间", "the limit resets")} {formatDateTime(failure.resets_at, locale)}</>}
      {failure?.signal === "text" && <> · {tx("来自运行时错误信息", "read from the runtime's error text")}</>}
    </p>
  );
}

export function RunCard({ initial, defaultOpen }: { initial: RunRecord; defaultOpen: boolean }) {
  return initial.metadata?.session_reset ? (
    <SessionResetCard record={initial} />
  ) : (
    <ClaudeRunCard initial={initial} defaultOpen={defaultOpen} />
  );
}

/** A /new: the Manager dropped its session here, so its next turn started a new one; no Claude ran. */
function SessionResetCard({ record }: { record: RunRecord }) {
  const { locale, tx } = useLocale();
  const reset = record.metadata?.session_reset;
  const origin = [
    reset?.channel,
    reset?.sender && `${tx("发送者", "sender")} ${reset.sender}`,
    reset?.chat && `${tx("会话", "chat")} ${reset.chat}`,
  ].filter(Boolean).join(" · ");
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg border border-border bg-card px-4 py-3 text-xs">
      <RotateCcw className="h-3.5 w-3.5 text-muted-foreground" />
      <span className="font-mono tabular-nums" title={formatDateTime(record.created_at, locale)}>{formatClock(record.created_at)}</span>
      <Badge variant="outline">{tx("新会话", "new session")}</Badge>
      <span className="min-w-0">
        {record.input_summary || "/new"} {tx("来自", "from")} {origin || tx("未知渠道", "an unknown channel")}
      </span>
      <span className="ml-auto min-w-0 truncate font-mono text-muted-foreground">
        {reset?.previous_session_id ? `${tx("已结束", "ended")} ${reset.previous_session_id}` : tx("无旧会话", "no session to end")}
      </span>
    </div>
  );
}

function ClaudeRunCard({ initial, defaultOpen }: { initial: RunRecord; defaultOpen: boolean }) {
  const { locale, tx } = useLocale();
  const [record, setRecord] = useState(initial);
  const [events, setEvents] = useState<LlmRecordEvent[]>([]);
  const [open, setOpen] = useState(defaultOpen);
  const [now, setNow] = useState(Date.now());
  const lastSeq = useRef(0);
  const [details, setDetails] = useState<"idle" | "loading" | "loaded" | "error">(
    "input_text" in initial && "output_text" in initial ? "loaded" : "idle",
  );
  const [detailError, setDetailError] = useState("");
  const fetchingDetails = useRef(false);
  const loadDetails = useCallback(async () => {
    if (fetchingDetails.current) return;
    fetchingDetails.current = true;
    setDetails("loading");
    setDetailError("");
    try {
      const latest = await fetchLlmRecord(initial.id);
      setRecord(latest);
      setDetails("loaded");
    } catch (error) {
      setDetailError(error instanceof Error ? error.message : String(error));
      setDetails("error");
    } finally {
      fetchingDetails.current = false;
    }
  }, [initial.id]);

  const hasFullRecord = "input_text" in record && "output_text" in record;
  useEffect(() => {
    if (hasFullRecord) {
      // A summary announcing completion must not leave a cached partial body behind.
      if (record.status === "running" && initial.status !== "running") void loadDetails();
    } else {
      setRecord(initial);
    }
  }, [initial, hasFullRecord, record.status, loadDetails]);

  useEffect(() => {
    if (open && details === "idle") void loadDetails();
  }, [open, details, loadDetails]);

  const load = useCallback(async () => {
    // Re-read the last row too: thinking progress is updated in place.
    const fresh = await fetchLlmRecordEvents(initial.id, Math.max(0, lastSeq.current - 1)).catch(() => []);
    if (fresh.length) {
      lastSeq.current = Math.max(lastSeq.current, fresh[fresh.length - 1].seq);
      setEvents((prev) => {
        const bySeq = new Map(prev.map((e) => [e.seq, e]));
        for (const e of fresh) bySeq.set(e.seq, e);
        return [...bySeq.values()].sort((a, b) => a.seq - b.seq);
      });
    }
  }, [initial.id]);

  useEffect(() => {
    if (open) load();
  }, [open, load]);

  // Even collapsed runs keep their elapsed time and heartbeat age current.
  useEffect(() => {
    if (record.status !== "running") return;
    const timer = setInterval(() => setNow(Date.now()), POLL_MS);
    return () => clearInterval(timer);
  }, [record.status]);

  // Full records and events are fetched only while expanded; updates arrive via SSE (fallback poll only when disconnected).
  useEffect(() => {
    if (record.status !== "running" || !open || details !== "loaded") return;
    return startRealtimeTopic(["task.changed", "task.activity", "system.changed"], async () => {
      const latest = await fetchLlmRecord(initial.id).catch(() => null);
      if (latest) setRecord(latest);
      if (open) await load();
    }, { immediate: false, fallbackPollMs: POLL_MS });
  }, [record.status, open, details, load, initial.id]);

  const started = new Date(record.created_at).getTime();
  const duration = record.duration_ms ?? now - started;
  const lastOutput = new Date(record.last_output_at ?? record.created_at).getTime();
  const idle = now - lastOutput;
  const stuck = record.status === "running" && idle > STUCK_AFTER_MS;
  const shown = displayEvents(events);
  const lastShown = shown[shown.length - 1];
  const thinkingNow = record.status === "running" && lastShown && isThinkingProgress(lastShown.item.event);
  const statusDisplay = locale === "zh" ? (RUN_STATUS_ZH[record.status] ?? record.status) : record.status;

  return (
    <div className="rounded-lg border border-border bg-card">
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3 text-left text-xs hover:bg-accent/30"
      >
        {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        <span className="font-mono tabular-nums" title={formatDateTime(record.created_at, locale)}>{formatClock(record.created_at)}</span>
        <Badge variant={record.status === "completed" ? "success" : record.status === "failed" ? "destructive" : "warning"}>
          {record.status === "running" && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
          {statusDisplay}
        </Badge>
        <OutsideModeBadge selection={record.mode_selection} />
        {failureLabel(record) && <Badge variant="outline" title={tx("运行失败原因", "Why the run failed")}>{failureLabel(record)}</Badge>}
        <span className="text-muted-foreground">{formatMs(duration, locale)}</span>
        {runProfile(record) && <span className="font-mono text-muted-foreground">{runProfile(record)?.name}</span>}
        {record.model && <span className="text-muted-foreground">{record.model}</span>}
        <RunUsage record={record} />
        {record.status === "running" && (
          <span className={cn("flex items-center gap-1", stuck ? "text-warning" : "text-muted-foreground")}>
            {stuck && <AlertTriangle className="h-3.5 w-3.5" />}
            {stuck
              ? tx(`已 ${formatMs(idle, locale)} 无输出 — 可能已卡住`, `no output for ${formatMs(idle, locale)} — may be stuck`)
              : tx(`上次输出于 ${formatMs(idle, locale)} 前`, `last output ${formatMs(idle, locale)} ago`)}
          </span>
        )}
        {thinkingNow && (
          <span className="flex items-center gap-1 text-primary">
            <Brain className="h-3.5 w-3.5" /> {tx("思考中", "thinking")} · ~{thinkingTokens(lastShown.item.event)} tokens
          </span>
        )}
        <span className="w-full min-w-0 text-muted-foreground sm:ml-auto sm:w-auto sm:flex-1">
          <span className="block truncate">{initial.input_summary}</span>
          {initial.output_summary && <span className="block truncate">{initial.output_summary}</span>}
        </span>
      </button>
      {open && (
        <div className="space-y-3 border-t border-border px-4 py-3">
          {(details === "idle" || details === "loading") && <p role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" /> {tx("正在加载运行详情…", "Loading run…")}
          </p>}
          {details === "error" && <div role="alert" className="flex flex-wrap items-center gap-2 text-xs text-destructive">
            <span>{tx(`无法加载本次运行：${detailError}`, `Could not load this run: ${detailError}`)}</span>
            <Button variant="outline" size="sm" className="min-h-11" onClick={() => void loadDetails()}>{tx("重试", "Retry")}</Button>
          </div>}
          {record.error && <p className="text-xs text-destructive">{tx("错误：", "Error: ")}{record.error}</p>}
          <FailureLine record={record} />
          <LaunchCommand record={record} />
          <SystemPrompt record={record} />
          <LoadedLibrary record={record} />
          <RuntimeCatalogSkips record={record} />
          {record.metadata?.ttadk_check && <p className="flex items-center gap-1 text-xs text-warning">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            {tx("本次运行启动前的 TTADK 登录检查：", "TTADK sign-in check before this run started: ")}{record.metadata.ttadk_check}
          </p>}
          <ModelRequests record={record} />
          {"input_text" in record && record.input_text && (
            <Collapsible icon={<User className="h-3 w-3" />} title={`${tx("输入", "Input")} · ${record.input_text.length} ${tx("字符", "chars")}`} defaultOpen={record.input_text.length < 400}>
              <Pre text={record.input_text} />
            </Collapsible>
          )}
          {events.length > 0 ? (
            <div className="space-y-2">
              {shown.map(({ item, startedAt }, i) => (
                <EventView
                  key={item.seq}
                  item={item}
                  startedAt={startedAt}
                  live={record.status === "running" && i === shown.length - 1}
                />
              ))}
            </div>
          ) : (
            <div className="space-y-2 text-xs text-muted-foreground">
              <p>
                {record.status === "running"
                  ? tx("正在等待首个事件…", "Waiting for the first event…")
                  : tx("本次运行没有完整记录：它产生于完整记录功能上线之前。", "No transcript for this run: it was recorded before full transcripts existed.")}
              </p>
              {"output_text" in record && record.output_text && <Pre text={record.output_text} />}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function ActivityList({ events }: { events: ActivityEvent[] }) {
  const { locale, tx } = useLocale();
  if (!events.length) return <p className="text-xs text-muted-foreground">{tx("暂无活动记录。", "No activity recorded.")}</p>;
  return (
    <div className="space-y-1">
      {events.map((ev) => (
        <div key={ev.seq} className="flex items-start gap-2 text-xs">
          <span className="shrink-0 font-mono tabular-nums text-muted-foreground" title={formatDateTime(ev.created_at, locale)}>
            {formatClock(ev.created_at)}
          </span>
          <Badge variant={ev.kind === "error" ? "destructive" : "outline"} className="shrink-0 text-[10px] py-0">{ev.kind}</Badge>
          <span className={cn("min-w-0 whitespace-pre-wrap break-words", ev.kind === "error" && "text-destructive")}>{ev.summary || ev.kind}</span>
        </div>
      ))}
    </div>
  );
}

const ROLE_RUN_LIMIT = 100;

/** Every recorded run of one role. Opening a run shows what that run loaded. */
function RoleHistory({ role }: { role: HistoryRole | null }) {
  const { locale, tx } = useLocale();
  const [runs, setRuns] = useState<LlmRecordSummary[] | null>(null);
  const hasRunning = runs?.some((run) => run.status === "running") ?? false;

  useEffect(() => {
    if (!role) {
      setRuns([]);
      return;
    }
    let active = true;
    setRuns(null);
    fetchLlmRecords({ role, limit: ROLE_RUN_LIMIT })
      .then((next) => { if (active) setRuns(next); })
      .catch(() => { if (active) setRuns([]); });
    return () => { active = false; };
  }, [role]);

  useEffect(() => {
    if (!role || !hasRunning) return;
    let active = true;
    const stop = startRealtimeTopic(["task.changed", "task.activity", "system.changed"], () =>
      fetchLlmRecords({ role, limit: ROLE_RUN_LIMIT })
        .then((next) => { if (active) setRuns(next); })
        .catch(() => {}),
    { immediate: false, fallbackPollMs: POLL_MS });
    return () => { active = false; stop(); };
  }, [role, hasRunning]);

  return (
    <div className="mx-auto max-w-5xl space-y-5 p-6">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Bot className="h-5 w-5 text-primary" />
        <h1 className="min-w-0 text-lg font-semibold">
          {role
            ? (locale === "zh" ? `${HISTORY_ROLE_LABELS.zh[role]}运行记录` : `${HISTORY_ROLE_LABELS.en[role]} runs`)
            : tx("运行历史", "History")}
        </h1>
      </div>
      <nav aria-label={tx("角色", "Roles")} className="flex flex-wrap gap-2">
        {HISTORY_ROLES.map((item) => (
          <a
            key={item}
            href={historyHref("", null, item)}
            aria-current={item === role ? "page" : undefined}
            className={cn(
              "inline-flex min-h-11 items-center rounded-md border px-3 text-xs font-medium",
              item === role ? "border-primary bg-primary/10 text-primary" : "border-border text-muted-foreground hover:bg-accent hover:text-foreground",
            )}
          >
            {HISTORY_ROLE_LABELS[locale][item]}
          </a>
        ))}
      </nav>
      <section className="space-y-2">
        <h2 className="text-sm font-semibold">{tx("运行记录", "Runs")}</h2>
        {!role ? (
          <p className="text-xs text-muted-foreground">{tx("请选择一个角色查看其运行记录。", "Pick a role to see its runs.")}</p>
        ) : runs === null ? (
          <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
        ) : runs.length === 0 ? (
          <p className="text-xs text-muted-foreground">{tx("暂无运行记录", "No runs yet")}</p>
        ) : (
          runs.map((record, i) => (
            <div key={record.id} className="space-y-1">
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-xs">
                <a href={historyHref(record.agent_id, record.task_id)} className="font-mono text-primary underline-offset-2 hover:underline">
                  {record.agent_id}
                </a>
                {record.task_role && <Badge variant="outline" className="font-mono">{runRoleLabel(record.task_role)}</Badge>}
                {record.task_id && (
                  <a href={`#tasks/${encodeURIComponent(record.task_id)}`} className="text-muted-foreground hover:text-foreground">
                    {tx("任务", "task")} {record.task_id}
                  </a>
                )}
              </div>
              <RunCard initial={record} defaultOpen={i === 0} />
            </div>
          ))
        )}
      </section>
    </div>
  );
}

export function AgentHistoryPage({ sub, query = "" }: { sub: string; query?: string }) {
  const route = useMemo(() => parseHistoryRoute(sub, query), [sub, query]);
  if (!route.agentId) return <RoleHistory role={route.role} />;
  return <OneAgentHistory agentId={route.agentId} routeTaskId={route.taskId} />;
}

function OneAgentHistory({ agentId, routeTaskId }: { agentId: string; routeTaskId: string | null }) {
  const { locale, tx } = useLocale();
  const role = agentRole(agentId);
  const [runs, setRuns] = useState<LlmRecordSummary[] | null>(null);
  const [activity, setActivity] = useState<ActivityEvent[]>([]);
  const [chat, setChat] = useState<DbChatMessage[]>([]);

  const taskId = routeTaskId ?? runs?.find((r) => r.task_id)?.task_id ?? (agentId.startsWith("planner-") ? agentId.slice("planner-".length) : null);
  // A Worker or Reviewer that ran as a role its task's Planner defined is named by it.
  const runRole = runs?.find((r) => r.task_role)?.task_role;
  const hasRunning = runs?.some((run) => run.status === "running") ?? false;

  useEffect(() => {
    let active = true;
    setRuns(null);
    fetchLlmRecords({ agent_id: agentId, limit: 50 })
      .then((next) => { if (active) setRuns(next); })
      .catch(() => { if (active) setRuns([]); });
    return () => { active = false; };
  }, [agentId]);

  useEffect(() => {
    if (!hasRunning) return;
    let active = true;
    const stop = startRealtimeTopic(["task.changed", "task.activity", "system.changed"], () =>
      fetchLlmRecords({ agent_id: agentId, limit: 50 })
        .then((next) => { if (active) setRuns(next); })
        .catch(() => {}),
    { immediate: false, fallbackPollMs: POLL_MS });
    return () => { active = false; stop(); };
  }, [agentId, hasRunning]);

  useEffect(() => {
    if (!taskId) return;
    fetchTaskActivity(taskId, 0, 1000)
      .then(({ activity: all }) => setActivity(all.filter((ev) => activityBelongsTo(ev, agentId))))
      .catch(() => setActivity([]));
    if (role === "Planner") {
      fetchChatMessages(`planner-${taskId}`).then(setChat).catch(() => setChat([]));
    }
  }, [taskId, agentId, role]);

  return (
    <div className="mx-auto max-w-5xl space-y-5 p-6">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <button
          type="button"
          onClick={() => window.history.back()}
          className="flex h-8 w-8 items-center justify-center rounded-md border border-border text-muted-foreground hover:bg-accent hover:text-foreground"
          title={tx("返回", "Back")}
        >
          <ArrowLeft className="h-4 w-4" />
        </button>
        <Bot className="h-5 w-5 text-primary" />
        <h1 className="min-w-0 break-all text-lg font-semibold">{agentId}</h1>
        <Badge variant="outline" className={cn("shrink-0", runRole && "font-mono")}>
          {runRole ? runRoleLabel(runRole) : agentRoleDisplay(role, locale)}
        </Badge>
        {taskId && (
          <a href={`#tasks/${taskId}`} className="text-xs text-muted-foreground hover:text-foreground">
            {tx("任务", "task")} {taskId}
          </a>
        )}
        <LlmRequestExport key={agentId} filter={{ agent_id: agentId }} checkVisibility />
      </div>

      {role === "Planner" && (
        <p className="text-xs text-muted-foreground">
          {tx(
            "规划者是此任务的编排智能体，负责拆解步骤、在每次执行者或评审者返回结果后作出决策，并回复你的消息。下方每条记录对应它的一个回合。",
            "The Planner is this task's Claude Code agent. It plans the steps, decides what happens after each Worker or Reviewer result, and answers your messages. Each run below is one of its turns.",
          )}
        </p>
      )}

      {(role === "Manager" || role === "Planner") && <ContextUsagePanel key={agentId} agentId={agentId} />}

      <section className="space-y-2">
        <h2 className="text-sm font-semibold">{tx("运行记录", "Runs")}</h2>
        {runs === null ? (
          <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
        ) : runs.length === 0 ? (
          <p className="text-xs text-muted-foreground">{tx("该智能体暂无运行记录。", "No Claude runs recorded for this agent.")}</p>
        ) : (
          runs.map((record, i) => <RunCard key={record.id} initial={record} defaultOpen={i === 0} />)
        )}
      </section>

      {role === "Planner" && (
        <section className="space-y-2">
          <h2 className="flex items-center gap-1.5 text-sm font-semibold">
            <MessageSquare className="h-4 w-4" /> {tx("与此规划者的对话", "Chat with this Planner")}
          </h2>
          {chat.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              {tx(
                "暂无消息。在工作台选择该规划者即可发消息；它会直接回复，并可将你的消息转交给正在执行的执行者或向计划追加步骤。",
                "No messages. Select this Planner on the Chat page to message it; it replies, and may pass your message to the running Worker or add steps to the plan.",
              )}
            </p>
          ) : (
            <div className="space-y-1">
              {chat.map((msg) => (
                <div key={msg.message_id} className="flex items-start gap-2 text-xs">
                  <span className="shrink-0 font-mono tabular-nums text-muted-foreground">{formatClock(msg.created_at)}</span>
                  <Badge variant="outline" className="shrink-0 text-[10px] py-0">{msg.role}</Badge>
                  <span className="whitespace-pre-wrap">{msg.content}</span>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {taskId && (
        <section className="space-y-2">
          <h2 className="text-sm font-semibold">{tx("任务内活动", "Activity in task")}</h2>
          <ActivityList events={activity} />
        </section>
      )}
    </div>
  );
}
