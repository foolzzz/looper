import { useId, useState } from "react";
import {
  AlertTriangle,
  CalendarClock,
  Check,
  Copy,
  Download,
  FileJson,
  RotateCcw,
  ShieldAlert,
  Upload,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { LABEL, SELECT } from "@/components/registry-ui";
import {
  exportEmployeeBlueprint,
  generateMeetingBrief,
  generateWarRoom,
  importEmployeeBlueprint,
  rollbackEmployeeBlueprint,
  type BlueprintExportResult,
  type BlueprintImportResult,
  type MeetingBriefResult,
  type WarRoomResult,
} from "@/lib/api-digital-employees";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";

function tierVariant(tier: "P0" | "P1" | "P2" | "P3"): "destructive" | "warning" | "outline" | "success" {
  if (tier === "P0" || tier === "P1") return "destructive";
  if (tier === "P2") return "warning";
  return "success";
}

function verdictVariant(
  verdict: "confirmed_incident" | "elevated_signal" | "no_active_alerts",
): "destructive" | "warning" | "success" {
  if (verdict === "confirmed_incident") return "destructive";
  if (verdict === "elevated_signal") return "warning";
  return "success";
}

function confidenceVariant(confidence: "high" | "medium" | "low"): "destructive" | "warning" | "outline" {
  if (confidence === "high") return "destructive";
  if (confidence === "medium") return "warning";
  return "outline";
}

async function copyTextSafe(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

function downloadJsonFile(filename: string, content: string): void {
  const blob = new Blob([content], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

interface DismissibleBannerProps {
  tone: "error" | "warning" | "success" | "info";
  role?: "alert" | "status";
  children: React.ReactNode;
  onDismiss: () => void;
  dismissLabel: string;
}

export function StudioBanner({
  tone,
  role = "status",
  children,
  onDismiss,
  dismissLabel,
}: DismissibleBannerProps) {
  const toneClass =
    tone === "error"
      ? "border-destructive/30 bg-destructive/15 text-destructive"
      : tone === "warning"
        ? "border-warning/30 bg-warning/15 text-warning"
        : tone === "success"
          ? "border-success/30 bg-success/15 text-success"
          : "border-border bg-muted text-foreground";
  return (
    <div
      role={role}
      className={`flex items-start justify-between gap-2 rounded-md border px-2.5 py-1.5 text-xs ${toneClass}`}
    >
      <div className="min-w-0 flex-1">{children}</div>
      <button
        type="button"
        aria-label={dismissLabel}
        onClick={onDismiss}
        className="shrink-0 rounded p-0.5 opacity-80 transition-opacity hover:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}

export function OncallWarRoomPanel({
  managerId,
  onStatus,
  onError,
}: {
  managerId: string;
  onStatus: (msg: string) => void;
  onError: (msg: string) => void;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [symptom, setSymptom] = useState("");
  const [projectId, setProjectId] = useState("");
  const [lookbackHours, setLookbackHours] = useState("24");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<WarRoomResult | null>(null);
  const [partialDismissed, setPartialDismissed] = useState(false);
  const [copied, setCopied] = useState(false);

  const handleGenerate = async () => {
    setBusy(true);
    onError("");
    onStatus("");
    setPartialDismissed(false);
    setCopied(false);
    try {
      const res = await generateWarRoom({
        manager_id: managerId,
        project_id: projectId.trim() || undefined,
        symptom: symptom.trim() || undefined,
        lookback_hours: Number(lookbackHours) || 24,
      });
      setResult(res);
      onStatus(
        tx(
          `三诊战情卡已生成（${res.blast_radius.severity_tier}，耗时 ${res.elapsed_ms}ms）。`,
          `War-Room card generated (${res.blast_radius.severity_tier}, ${res.elapsed_ms}ms).`,
        ),
      );
    } catch (caught) {
      onError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleCopy = async () => {
    if (!result) return;
    const ok = await copyTextSafe(result.markdown);
    setCopied(ok);
    onStatus(
      ok
        ? tx("已复制三诊 Markdown 到剪贴板。", "Copied War-Room Markdown to clipboard.")
        : tx("剪贴板不可用，请从下方手动复制。", "Clipboard unavailable; copy from the summary below."),
    );
  };

  const verdictLabel = (v: WarRoomResult["authenticity"]["verdict"]) => {
    if (v === "confirmed_incident") return tx("确认存在活跃告警", "Confirmed Incident");
    if (v === "elevated_signal") return tx("存在异常信号", "Elevated Signal");
    return tx("暂无活跃告警", "No Active Alerts");
  };

  return (
    <div className="space-y-3" data-panel="warroom">
      <div className="grid gap-2 rounded-md border border-border bg-card p-2.5 sm:grid-cols-3">
        <div className="sm:col-span-2">
          <label className={LABEL} htmlFor={`${id}-wr-symptom`}>
            {tx("现象 / 告警症状（可选）", "Symptom / Alert Signal (optional)")}
          </label>
          <Input
            id={`${id}-wr-symptom`}
            value={symptom}
            onChange={(e) => setSymptom(e.target.value)}
            placeholder={tx("例如：网关 5xx 激增、队列积压、PR 盯防熔断…", "e.g. gateway 5xx spike, queue lag, watch breaker…")}
          />
        </div>
        <div>
          <label className={LABEL} htmlFor={`${id}-wr-hours`}>
            {tx("回溯窗口", "Lookback Window")}
          </label>
          <select
            id={`${id}-wr-hours`}
            className={SELECT}
            value={lookbackHours}
            onChange={(e) => setLookbackHours(e.target.value)}
          >
            <option value="6">{tx("最近 6 小时", "Last 6h")}</option>
            <option value="24">{tx("最近 24 小时", "Last 24h")}</option>
            <option value="72">{tx("最近 72 小时", "Last 72h")}</option>
          </select>
        </div>
        <div className="sm:col-span-2">
          <label className={LABEL} htmlFor={`${id}-wr-proj`}>
            {tx("限定项目 ID（可选）", "Project ID Filter (optional)")}
          </label>
          <Input
            id={`${id}-wr-proj`}
            value={projectId}
            onChange={(e) => setProjectId(e.target.value)}
            placeholder={tx("留空则聚合全部项目", "Leave empty to aggregate across all projects")}
          />
        </div>
        <div className="flex items-end gap-2">
          <Button
            type="button"
            size="sm"
            disabled={busy}
            data-warroom-generate=""
            onClick={() => void handleGenerate()}
          >
            <ShieldAlert className="h-3.5 w-3.5" />
            {busy
              ? tx("正在拉齐三诊数据…", "Generating…")
              : tx("生成 30 秒三诊战情卡", "Generate 30s War-Room Brief")}
          </Button>
        </div>
      </div>

      {!result ? (
        <p className="text-xs text-muted-foreground">
          {tx(
            "点击上方按钮在 30 秒有界超时内并发拉齐活跃事件、实体盯防与失败任务，生成止损优先「真实性 → 影响面 → 根因假设 → 止损建议」四段战情卡。",
            "Click above to concurrently aggregate active incidents, EntityWatches, and failed tasks within a 30s timeout into a 4-section stop-loss Three-Diagnostics card.",
          )}
        </p>
      ) : (
        <div className="space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <Badge variant={tierVariant(result.blast_radius.severity_tier)}>
                {result.blast_radius.severity_tier}
              </Badge>
              <Badge variant={verdictVariant(result.authenticity.verdict)}>
                {verdictLabel(result.authenticity.verdict)}
              </Badge>
              <span className="text-xs text-muted-foreground">
                {tx(`耗时 ${result.elapsed_ms}ms`, `${result.elapsed_ms}ms`)}
              </span>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-warroom-copy=""
              onClick={() => void handleCopy()}
            >
              {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? tx("已复制", "Copied") : tx("复制 Markdown", "Copy Markdown")}
            </Button>
          </div>

          {result.partial && !partialDismissed && (
            <StudioBanner
              tone="warning"
              role="alert"
              dismissLabel={tx("关闭降级提示", "Dismiss partial warning")}
              onDismiss={() => setPartialDismissed(true)}
            >
              <div className="flex items-center gap-1.5">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                <span>
                  {tx("部分数据源超时或不可用，已降级返回其余数据：", "Partial result — degraded source(s): ")}
                  {result.degraded_sources.map((d) => `${d.source} (${d.reason})`).join(", ")}
                </span>
              </div>
            </StudioBanner>
          )}

          <div className="grid gap-2.5 md:grid-cols-2">
            {/* 1. Authenticity */}
            <section className="space-y-1.5 rounded-md border border-border bg-card p-2.5">
              <h4 className="text-xs font-semibold text-foreground">
                {tx("1. 真实性核验（Authenticity）", "1. Alert Verification (Authenticity)")}
              </h4>
              <p className="text-xs text-muted-foreground">{result.authenticity.summary}</p>
              <div className="flex flex-wrap gap-1">
                <Badge variant="outline">
                  {tx(`活跃 ${result.authenticity.active_incident_count}`, `Active ${result.authenticity.active_incident_count}`)}
                </Badge>
                <Badge variant="outline">
                  {tx(`未确认 ${result.authenticity.open_incident_count}`, `Open ${result.authenticity.open_incident_count}`)}
                </Badge>
                {Object.entries(result.authenticity.severity_breakdown).map(([sev, cnt]) =>
                  cnt > 0 ? (
                    <Badge key={sev} variant={sev === "critical" || sev === "error" ? "destructive" : "outline"}>
                      {sev}: {cnt}
                    </Badge>
                  ) : null,
                )}
              </div>
              {result.authenticity.repeat_patterns.length > 0 && (
                <ul className="space-y-1 pt-1 text-xs text-foreground">
                  {result.authenticity.repeat_patterns.map((rp) => (
                    <li key={rp.incident_id} className="rounded bg-muted px-2 py-1">
                      <span className="font-medium">{rp.component}</span> ×{rp.occurrences} — {rp.summary}
                    </li>
                  ))}
                </ul>
              )}
            </section>

            {/* 2. Blast Radius */}
            <section className="space-y-1.5 rounded-md border border-border bg-card p-2.5">
              <h4 className="text-xs font-semibold text-foreground">
                {tx("2. 影响面评估（Blast Radius）", "2. Blast Radius")}
              </h4>
              <p className="text-xs text-muted-foreground">{result.blast_radius.summary}</p>
              {result.blast_radius.affected_components.length > 0 && (
                <div className="flex flex-wrap gap-1">
                  {result.blast_radius.affected_components.map((comp) => (
                    <Badge key={comp} variant="outline">{comp}</Badge>
                  ))}
                </div>
              )}
              {result.blast_radius.affected_projects.length > 0 && (
                <ul className="space-y-1 text-xs text-muted-foreground">
                  {result.blast_radius.affected_projects.map((p) => (
                    <li key={p.project_id || p.project_name}>
                      {p.project_name}: {tx(`失败 ${p.failed_count} / 阻塞 ${p.blocked_count}`, `failed ${p.failed_count} / blocked ${p.blocked_count}`)}
                    </li>
                  ))}
                </ul>
              )}
              {result.blast_radius.affected_watches.length > 0 && (
                <ul className="space-y-1 text-xs text-muted-foreground">
                  {result.blast_radius.affected_watches.slice(0, 4).map((w) => (
                    <li key={w.watch_id}>
                      <code>{w.entity_ref}</code> [{w.state}] ({w.attempt_count}/{w.max_attempts})
                    </li>
                  ))}
                </ul>
              )}
            </section>

            {/* 3. Root Cause Hypotheses */}
            <section className="space-y-1.5 rounded-md border border-border bg-card p-2.5">
              <h4 className="text-xs font-semibold text-foreground">
                {tx("3. 根因假设（Root Cause Candidates）", "3. Root Cause Hypotheses")}
              </h4>
              {result.root_cause_hypotheses.length === 0 ? (
                <p className="text-xs text-muted-foreground">
                  {tx("本地存储中暂无匹配的根因线索。", "No matching root-cause candidates in local stores.")}
                </p>
              ) : (
                <ol className="space-y-1.5 text-xs">
                  {result.root_cause_hypotheses.map((h) => (
                    <li key={`${h.rank}-${h.title}`} className="rounded bg-muted p-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge variant={confidenceVariant(h.confidence)}>#{h.rank} {h.confidence}</Badge>
                        <span className="font-medium text-foreground">{h.title}</span>
                      </div>
                      {h.evidence.length > 0 && (
                        <p className="mt-1 text-muted-foreground">{h.evidence.join(" · ")}</p>
                      )}
                    </li>
                  ))}
                </ol>
              )}
            </section>

            {/* 4. Stop-Loss Actions */}
            <section className="space-y-1.5 rounded-md border border-border bg-card p-2.5">
              <h4 className="text-xs font-semibold text-foreground">
                {tx("4. 止损建议（Immediate Stop-Loss）", "4. Immediate Stop-Loss Actions")}
              </h4>
              <ul className="space-y-1.5 text-xs">
                {result.stop_loss_actions.map((act, idx) => (
                  <li key={`${act.action_type}-${idx}`} className="rounded bg-muted p-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Badge variant={tierVariant(act.priority)}>{act.priority}</Badge>
                      <span className="font-medium text-foreground">{act.title}</span>
                      {act.requires_confirmation && (
                        <Badge variant="warning">{tx("需确认", "Confirm")}</Badge>
                      )}
                    </div>
                    <p className="mt-1 text-muted-foreground">{act.detail}</p>
                  </li>
                ))}
              </ul>
            </section>
          </div>
        </div>
      )}
    </div>
  );
}

export function MeetingBriefPanel({
  managerId,
  onStatus,
  onError,
}: {
  managerId: string;
  onStatus: (msg: string) => void;
  onError: (msg: string) => void;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [title, setTitle] = useState("");
  const [topic, setTopic] = useState("");
  const [projectId, setProjectId] = useState("");
  const [participants, setParticipants] = useState("");
  const [lookbackHours, setLookbackHours] = useState("48");
  const [busy, setBusy] = useState(false);
  const [brief, setBrief] = useState<MeetingBriefResult | null>(null);
  const [partialDismissed, setPartialDismissed] = useState(false);
  const [copied, setCopied] = useState(false);

  const handleGenerate = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    onError("");
    onStatus("");
    setPartialDismissed(false);
    setCopied(false);
    try {
      const res = await generateMeetingBrief({
        title: title.trim() || undefined,
        topic: topic.trim() || undefined,
        manager_id: managerId,
        project_id: projectId.trim() || undefined,
        participants: participants.split(",").map((p) => p.trim()).filter(Boolean),
        lookback_hours: Number(lookbackHours) || 48,
      });
      setBrief(res);
      onStatus(
        tx(
          `会前简报已生成（TL;DR ${res.headline.length}/200 字）。`,
          `Pre-meeting brief generated (TL;DR ${res.headline.length}/200 chars).`,
        ),
      );
    } catch (caught) {
      onError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleCopy = async () => {
    if (!brief) return;
    const ok = await copyTextSafe(brief.markdown);
    setCopied(ok);
    onStatus(
      ok
        ? tx("已复制会前简报 Markdown 到剪贴板。", "Copied meeting brief Markdown to clipboard.")
        : tx("剪贴板不可用，请手动复制。", "Clipboard unavailable; copy manually."),
    );
  };

  return (
    <div className="space-y-3" data-panel="brief">
      <form className="grid gap-2 rounded-md border border-border bg-card p-2.5 sm:grid-cols-2" onSubmit={(e) => void handleGenerate(e)}>
        <div>
          <label className={LABEL} htmlFor={`${id}-mb-title`}>
            {tx("会议名称（可选）", "Meeting Title (optional)")}
          </label>
          <Input
            id={`${id}-mb-title`}
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder={tx("例如：发布评审 / 周会同步", "e.g. Release Readiness Sync")}
          />
        </div>
        <div>
          <label className={LABEL} htmlFor={`${id}-mb-topic`}>
            {tx("议题关键词", "Meeting Topic / Keywords")}
          </label>
          <Input
            id={`${id}-mb-topic`}
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
            placeholder={tx("例如：结账延迟、数据库迁移、网关限流", "e.g. checkout latency, db migration")}
          />
        </div>
        <div>
          <label className={LABEL} htmlFor={`${id}-mb-proj`}>
            {tx("限定项目 ID（可选）", "Project ID Filter (optional)")}
          </label>
          <Input
            id={`${id}-mb-proj`}
            value={projectId}
            onChange={(e) => setProjectId(e.target.value)}
            placeholder={tx("留空则关联全部项目", "Leave empty for all projects")}
          />
        </div>
        <div className="grid grid-cols-2 gap-2">
          <div>
            <label className={LABEL} htmlFor={`${id}-mb-part`}>
              {tx("参会人（逗号分隔）", "Participants")}
            </label>
            <Input
              id={`${id}-mb-part`}
              value={participants}
              onChange={(e) => setParticipants(e.target.value)}
              placeholder="Alice, Bob"
            />
          </div>
          <div>
            <label className={LABEL} htmlFor={`${id}-mb-hours`}>
              {tx("回溯窗口", "Lookback")}
            </label>
            <select
              id={`${id}-mb-hours`}
              className={SELECT}
              value={lookbackHours}
              onChange={(e) => setLookbackHours(e.target.value)}
            >
              <option value="24">{tx("24 小时", "24h")}</option>
              <option value="48">{tx("48 小时", "48h")}</option>
              <option value="72">{tx("72 小时", "72h")}</option>
            </select>
          </div>
        </div>
        <div className="sm:col-span-2">
          <Button type="submit" size="sm" disabled={busy} data-brief-generate="">
            <CalendarClock className="h-3.5 w-3.5" />
            {busy
              ? tx("正在整理上下文…", "Generating brief…")
              : tx("生成会前 5 分钟简报", "Generate 5-Min Brief")}
          </Button>
        </div>
      </form>

      {!brief ? (
        <p className="text-xs text-muted-foreground">
          {tx(
            "按会议主题关联近期任务进展、活跃盯防、事件与未闭环台账，提炼 ≤200 字 TL;DR 与会前备忘清单。",
            "Correlates recent tasks, watches, incidents, and open ledger items into a <=200-char TL;DR and structured pre-meeting checklist.",
          )}
        </p>
      ) : (
        <div className="space-y-2.5">
          {brief.partial && !partialDismissed && (
            <StudioBanner
              tone="warning"
              role="alert"
              dismissLabel={tx("关闭降级提示", "Dismiss partial warning")}
              onDismiss={() => setPartialDismissed(true)}
            >
              {tx("部分数据源不可用：", "Partial brief — degraded source(s): ")}
              {brief.degraded_sources.map((d) => `${d.source} (${d.reason})`).join(", ")}
            </StudioBanner>
          )}

          <div className="rounded-md border border-border bg-primary/15 p-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Badge variant="outline">TL;DR</Badge>
                <span className="text-xs text-muted-foreground">{brief.headline.length}/200</span>
              </div>
              <Button
                type="button"
                size="sm"
                variant="outline"
                data-brief-copy=""
                onClick={() => void handleCopy()}
              >
                {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                {copied ? tx("已复制", "Copied") : tx("复制 Markdown", "Copy Markdown")}
              </Button>
            </div>
            <p className="mt-1.5 text-sm font-medium text-foreground" data-brief-headline="">
              {brief.headline}
            </p>
          </div>

          <div className="grid gap-2.5 md:grid-cols-2">
            {(
              [
                {
                  key: "progress",
                  title: tx("近期进展", "Recent Progress"),
                  items: brief.recent_progress,
                  empty: tx("窗口内暂无记录进展。", "No recent progress recorded."),
                },
                {
                  key: "risks",
                  title: tx("未闭环风险", "Open Risks"),
                  items: brief.open_risks,
                  empty: tx("暂无未闭环风险。", "No open risks detected."),
                },
                {
                  key: "decisions",
                  title: tx("待拍板决策", "Decisions Needed"),
                  items: brief.decisions_needed,
                  empty: tx("暂无待决策事项。", "No pending decisions."),
                },
                {
                  key: "questions",
                  title: tx("建议提问", "Suggested Questions"),
                  items: brief.suggested_questions,
                  empty: tx("暂无建议提问。", "No suggested questions."),
                },
              ] as const
            ).map((sec) => (
              <section key={sec.key} className="space-y-1.5 rounded-md border border-border bg-card p-2.5">
                <h4 className="text-xs font-semibold text-foreground">
                  {sec.title} ({sec.items.length})
                </h4>
                {sec.items.length === 0 ? (
                  <p className="text-xs text-muted-foreground">{sec.empty}</p>
                ) : (
                  <ul className="list-disc space-y-1 pl-4 text-xs text-foreground">
                    {sec.items.map((line, i) => (
                      <li key={i}>{line}</li>
                    ))}
                  </ul>
                )}
              </section>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

export function PortableBlueprintPanel({
  managerId,
  onStatus,
  onError,
  onApplied,
}: {
  managerId: string;
  onStatus: (msg: string) => void;
  onError: (msg: string) => void;
  onApplied?: () => void;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [busy, setBusy] = useState(false);
  const [exported, setExported] = useState<BlueprintExportResult | null>(null);
  const [copiedExport, setCopiedExport] = useState(false);

  const [importText, setImportText] = useState("");
  const [applyWatches, setApplyWatches] = useState(false);
  const [preview, setPreview] = useState<BlueprintImportResult | null>(null);
  const [warningsDismissed, setWarningsDismissed] = useState(false);
  const [lastSnapshotId, setLastSnapshotId] = useState<string | null>(null);

  const handleExport = async () => {
    setBusy(true);
    onError("");
    onStatus("");
    setCopiedExport(false);
    try {
      const res = await exportEmployeeBlueprint({ employee_id: managerId });
      setExported(res);
      onStatus(
        tx(
          `已导出脱敏蓝图 ${res.filename}（已脱敏 ${res.redaction_summary.redacted_count} 处）。`,
          `Exported sanitized blueprint ${res.filename} (${res.redaction_summary.redacted_count} redaction(s)).`,
        ),
      );
    } catch (caught) {
      onError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleDownload = () => {
    if (!exported) return;
    downloadJsonFile(exported.filename, JSON.stringify(exported.blueprint, null, 2));
    onStatus(tx(`已开始下载 ${exported.filename}。`, `Downloading ${exported.filename}.`));
  };

  const handleCopyExport = async () => {
    if (!exported) return;
    const ok = await copyTextSafe(JSON.stringify(exported.blueprint, null, 2));
    setCopiedExport(ok);
    onStatus(
      ok
        ? tx("已复制蓝图 JSON 到剪贴板。", "Copied blueprint JSON to clipboard.")
        : tx("剪贴板不可用，请手动复制。", "Clipboard unavailable; copy manually."),
    );
  };

  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const content = await file.text();
      setImportText(content);
      setPreview(null);
      setWarningsDismissed(false);
    } catch (caught) {
      onError(errorText(caught));
    }
  };

  const handleDryRun = async () => {
    if (!importText.trim()) return;
    setBusy(true);
    onError("");
    onStatus("");
    setWarningsDismissed(false);
    try {
      const res = await importEmployeeBlueprint({
        blueprint_json: importText,
        target_employee_id: managerId,
        dry_run: true,
        apply_watch_templates: applyWatches,
      });
      setPreview(res);
      onStatus(
        tx(
          `Dry-Run 预览完成：新增 ${res.diff.added.length} 项、更新 ${res.diff.updated.length} 项、未变 ${res.diff.unchanged.length} 项（尚未写入）。`,
          `Dry-Run preview ready: ${res.diff.added.length} added, ${res.diff.updated.length} updated, ${res.diff.unchanged.length} unchanged (no changes written).`,
        ),
      );
    } catch (caught) {
      setPreview(null);
      onError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmApply = async () => {
    if (!preview || !importText.trim()) return;
    setBusy(true);
    onError("");
    onStatus("");
    try {
      const res = await importEmployeeBlueprint({
        blueprint_json: importText,
        target_employee_id: managerId,
        dry_run: false,
        apply_watch_templates: applyWatches,
      });
      setPreview(res);
      setLastSnapshotId(res.rollback_snapshot_id);
      onStatus(
        tx(
          `蓝图已应用，已自动生成回滚快照 ${res.rollback_snapshot_id ?? ""}。`,
          `Blueprint applied. Rollback snapshot created: ${res.rollback_snapshot_id ?? ""}.`,
        ),
      );
      onApplied?.();
    } catch (caught) {
      onError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const handleRollback = async () => {
    if (!lastSnapshotId) return;
    setBusy(true);
    onError("");
    onStatus("");
    try {
      const res = await rollbackEmployeeBlueprint({ snapshot_id: lastSnapshotId });
      setLastSnapshotId(null);
      setPreview(null);
      onStatus(
        tx(
          `已回滚快照 ${res.snapshot_id}（恢复 ${res.restored_playbooks.length} 份手册、移除 ${res.removed_playbooks.length} 份新增手册）。`,
          `Rolled back snapshot ${res.snapshot_id} (restored ${res.restored_playbooks.length} playbook(s), removed ${res.removed_playbooks.length}).`,
        ),
      );
      onApplied?.();
    } catch (caught) {
      onError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3" data-panel="blueprint">
      {/* Export section */}
      <section className="space-y-2 rounded-md border border-border bg-card p-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h4 className="text-xs font-semibold text-foreground">
              {tx("导出可移植 Bot 蓝图", "Export Portable Bot Blueprint")}
            </h4>
            <p className="text-xs text-muted-foreground">
              {tx(
                "生成 looper-employee-blueprint/v1（.looper-employee.json），自动剥离密钥、本机绝对路径、个人邮箱与私有地址并附 SHA-256 校验和。",
                "Generates looper-employee-blueprint/v1 (.looper-employee.json) with secrets, local paths, emails, and private URLs redacted plus SHA-256 digest.",
              )}
            </p>
          </div>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy}
            data-blueprint-export=""
            onClick={() => void handleExport()}
          >
            <FileJson className="h-3.5 w-3.5" />
            {tx("导出蓝图", "Export Blueprint")}
          </Button>
        </div>

        {exported && (
          <div className="space-y-2 rounded-md border border-border bg-muted p-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                <Badge variant="outline">{exported.filename}</Badge>
                <Badge variant="outline">sha256: {exported.sha256.slice(0, 12)}…</Badge>
                <Badge variant="success">
                  {tx(
                    `已脱敏 ${exported.redaction_summary.redacted_count} 处`,
                    `${exported.redaction_summary.redacted_count} redacted`,
                  )}
                </Badge>
              </div>
              <div className="flex items-center gap-1.5">
                <Button type="button" size="sm" variant="outline" onClick={handleDownload}>
                  <Download className="h-3.5 w-3.5" />
                  {tx("下载 JSON", "Download JSON")}
                </Button>
                <Button type="button" size="sm" variant="outline" onClick={() => void handleCopyExport()}>
                  {copiedExport ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  {copiedExport ? tx("已复制", "Copied") : tx("复制 JSON", "Copy JSON")}
                </Button>
              </div>
            </div>
            <pre className="max-h-40 overflow-auto rounded border border-border bg-card p-2 text-xs text-foreground">
              {JSON.stringify(exported.blueprint, null, 2)}
            </pre>
          </div>
        )}
      </section>

      {/* Import section (Mandatory Dry-Run -> Apply) */}
      <section className="space-y-2 rounded-md border border-border bg-card p-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h4 className="text-xs font-semibold text-foreground">
              {tx("导入 Bot 蓝图（先 Dry-Run 预览，再确认应用）", "Import Bot Blueprint (Mandatory Dry-Run Preview)")}
            </h4>
            <p className="text-xs text-muted-foreground">
              {tx(
                "强制校验 schema 与 SHA-256 完整性，拒绝未脱敏凭据；应用前自动持久化回滚快照。",
                "Validates schema and SHA-256 integrity, rejects raw secrets, and persists a pre-import rollback snapshot before applying.",
              )}
            </p>
          </div>
          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-foreground hover:bg-muted">
            <Upload className="h-3.5 w-3.5" />
            <span>{tx("选择 .json 文件", "Load .json file")}</span>
            <input
              type="file"
              accept=".json,application/json"
              className="sr-only"
              onChange={(e) => void handleFileUpload(e)}
            />
          </label>
        </div>

        <div>
          <label className={LABEL} htmlFor={`${id}-bp-json`}>
            {tx("蓝图 JSON 内容", "Blueprint JSON")}
          </label>
          <textarea
            id={`${id}-bp-json`}
            rows={5}
            className="w-full rounded-md border border-input bg-transparent p-2 font-mono text-xs text-foreground"
            value={importText}
            onChange={(e) => {
              setImportText(e.target.value);
              setPreview(null);
            }}
            placeholder='{"schema_version":"looper-employee-blueprint/v1","sha256":"...","payload":{...}}'
          />
        </div>

        <label className="flex items-center gap-2 text-xs text-muted-foreground">
          <input
            type="checkbox"
            checked={applyWatches}
            onChange={(e) => {
              setApplyWatches(e.target.checked);
              setPreview(null);
            }}
          />
          {tx("同时导入 Watch 盯防模板（重置为 watching 状态）", "Also import Watch templates (initialized in watching state)")}
        </label>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy || !importText.trim()}
            data-blueprint-dryrun=""
            onClick={() => void handleDryRun()}
          >
            {tx("1. Dry-Run 预览变更", "1. Preview Diff (Dry-Run)")}
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={busy || !preview || !preview.dry_run}
            data-blueprint-apply=""
            onClick={() => void handleConfirmApply()}
          >
            {tx("2. 确认应用蓝图", "2. Confirm & Apply Blueprint")}
          </Button>
        </div>

        {preview && (
          <div className="space-y-2 rounded-md border border-border bg-muted p-2.5" data-blueprint-diff="">
            <div className="flex flex-wrap items-center gap-1.5 text-xs">
              <Badge variant={preview.applied ? "success" : "warning"}>
                {preview.applied ? tx("已应用", "Applied") : tx("Dry-Run 预览（未写入）", "Dry-Run Preview (Read-Only)")}
              </Badge>
              <Badge variant="success">
                {tx(`新增 ${preview.diff.added.length}`, `Added ${preview.diff.added.length}`)}
              </Badge>
              <Badge variant="warning">
                {tx(`更新 ${preview.diff.updated.length}`, `Updated ${preview.diff.updated.length}`)}
              </Badge>
              <Badge variant="outline">
                {tx(`未变 ${preview.diff.unchanged.length}`, `Unchanged ${preview.diff.unchanged.length}`)}
              </Badge>
            </div>

            {preview.warnings.length > 0 && !warningsDismissed && (
              <StudioBanner
                tone="warning"
                role="alert"
                dismissLabel={tx("关闭警告", "Dismiss warnings")}
                onDismiss={() => setWarningsDismissed(true)}
              >
                <ul className="list-disc space-y-0.5 pl-4">
                  {preview.warnings.map((w, idx) => (
                    <li key={idx}>{w}</li>
                  ))}
                </ul>
              </StudioBanner>
            )}

            {(preview.diff.added.length > 0 || preview.diff.updated.length > 0) && (
              <ul className="space-y-1 text-xs">
                {preview.diff.added.map((item, i) => (
                  <li key={`add-${i}`} className="rounded bg-card px-2 py-1 text-success">
                    + [{item.kind}] {item.key} — {item.summary}
                  </li>
                ))}
                {preview.diff.updated.map((item, i) => (
                  <li key={`upd-${i}`} className="rounded bg-card px-2 py-1 text-warning">
                    ~ [{item.kind}] {item.key} — {item.summary}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}

        {lastSnapshotId && (
          <StudioBanner
            tone="success"
            role="status"
            dismissLabel={tx("关闭快照提示", "Dismiss snapshot notice")}
            onDismiss={() => setLastSnapshotId(null)}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span>
                {tx("导入前快照已保存：", "Pre-import rollback snapshot: ")}
                <code data-rollback-snapshot-id="">{lastSnapshotId}</code>
              </span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={busy}
                data-blueprint-rollback=""
                onClick={() => void handleRollback()}
              >
                <RotateCcw className="h-3.5 w-3.5" />
                {tx("一键回滚", "Rollback Snapshot")}
              </Button>
            </div>
          </StudioBanner>
        )}
      </section>
    </div>
  );
}
