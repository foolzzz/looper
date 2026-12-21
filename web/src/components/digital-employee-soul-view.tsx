import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Download,
  FileCode2,
  Layers,
  Loader2,
  Play,
  RefreshCw,
  Scissors,
  Sparkles,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  fetchEmployeeSoulAssembly,
  type SoulAssemblyAudience,
  type SoulAssemblyLayer,
  type SoulAssemblyResult,
} from "@/lib/api-digital-employees";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

type SoulSubView = "pipeline" | "markdown";

function statusBadgeMeta(
  status: SoulAssemblyLayer["status"],
  tx: (zh: string, en: string) => string,
): { label: string; className: string } {
  switch (status) {
    case "active":
      return {
        label: tx("已注入", "Active"),
        className: "border-success/30 bg-success/15 text-success",
      };
    case "standby":
      return {
        label: tx("按需待命", "Standby"),
        className: "border-primary/30 bg-primary/15 text-primary",
      };
    case "omitted":
      return {
        label: tx("当前受众已隔离", "Omitted"),
        className: "border-border bg-muted text-muted-foreground",
      };
  }
}

function envelopeLabel(
  envelope: SoulAssemblyLayer["envelope"],
  tx: (zh: string, en: string) => string,
): string {
  switch (envelope) {
    case "system_prompt":
      return tx("System Prompt", "System Prompt");
    case "turn_context":
      return tx("首轮 Turn Context", "Turn-1 Context");
    case "autonomy":
      return tx("自治态势", "Autonomy");
  }
}

export function DigitalEmployeeSoulView({
  managerId,
  refreshToken = 0,
  onJumpToConfig,
  onOpenPromptDiet,
}: {
  managerId: string;
  refreshToken?: number;
  onJumpToConfig: (editTarget: string) => void;
  onOpenPromptDiet: () => void;
}) {
  const { locale, tx } = useWorkLocale();
  const [subView, setSubView] = useState<SoulSubView>("pipeline");
  const [audience, setAudience] = useState<SoulAssemblyAudience>("operator");
  const [sampleDraft, setSampleDraft] = useState("");
  const [submittedSample, setSubmittedSample] = useState("");
  const [data, setData] = useState<SoulAssemblyResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [expandedLayers, setExpandedLayers] = useState<Record<string, boolean>>({});
  const [copied, setCopied] = useState(false);

  const load = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError("");
      try {
        const res = await fetchEmployeeSoulAssembly(
          {
            manager_id: managerId,
            audience,
            ...(submittedSample.trim() ? { sample_message: submittedSample.trim() } : {}),
          },
          signal,
        );
        if (signal?.aborted) return;
        setData(res);
        setExpandedLayers((prev) => {
          const next: Record<string, boolean> = {};
          for (const layer of res.layers) {
            if (layer.status === "omitted") {
              next[layer.layer_id] = false;
            } else {
              next[layer.layer_id] =
                layer.layer_id in prev ? prev[layer.layer_id] : layer.default_expanded;
            }
          }
          if (res.matched_playbooks.length > 0) {
            next.on_demand_playbooks = true;
          }
          return next;
        });
      } catch (err) {
        if (signal?.aborted) return;
        setError(errorText(err));
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [managerId, audience, submittedSample],
  );

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load, refreshToken]);

  // Reset sample draft when switching digital employees
  useEffect(() => {
    setSampleDraft("");
    setSubmittedSample("");
    setExpandedLayers({});
  }, [managerId]);

  const handleCopyMarkdown = async () => {
    if (!data?.soul_markdown) return;
    try {
      await navigator.clipboard.writeText(data.soul_markdown);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // clipboard unavailable
    }
  };

  const handleDownloadMarkdown = () => {
    if (!data?.soul_markdown) return;
    const blob = new Blob([data.soul_markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${data.employee.manager_id}-SOUL.md`;
    document.body.append(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  };

  const toggleLayer = (layerId: string) => {
    setExpandedLayers((prev) => ({ ...prev, [layerId]: !prev[layerId] }));
  };

  const expandAll = (open: boolean) => {
    if (!data) return;
    const next: Record<string, boolean> = {};
    for (const layer of data.layers) next[layer.layer_id] = open;
    setExpandedLayers(next);
  };

  const audiences: Array<{ id: SoulAssemblyAudience; zh: string; en: string }> = [
    { id: "operator", zh: "操作者私聊 / 控制台", en: "Operator DM / Console" },
    { id: "group", zh: "共享群聊", en: "Shared Group" },
    { id: "client", zh: "外部 API 客户端", en: "API Client" },
  ];

  const budget = data?.budget;

  return (
    <div data-employee-soul-view="" className="space-y-4">
      {/* Controls & Budget Card */}
      <Card className="space-y-4 p-4 sm:p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <Sparkles className="h-4 w-4 text-primary" aria-hidden="true" />
              <h2 className="text-sm font-semibold text-foreground">
                {tx("Prompt 组装与启始状态 (SOUL.md)", "Prompt Assembly & Initial State (SOUL.md)")}
              </h2>
              {data?.employee.runtime && (
                <Badge variant="outline" className="font-mono text-[10px]">
                  {data.employee.runtime} · {data.employee.system_prompt_mode}
                </Badge>
              )}
              {data?.employee.profile_name && (
                <Badge variant="default" className="text-[10px]">
                  {data.employee.profile_name}
                </Badge>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              {tx(
                "按真实运行时注入顺序（System Prompt → Turn-1 Context → Autonomy）还原该 Bot 启动新会话时的完整上下文、受众隔离边界与按需 Playbook 触发结果。",
                "Mirrors the exact runtime injection order (System Prompt -> Turn-1 Context -> Autonomy), audience isolation boundary, and on-demand Playbook triggers on a fresh session.",
              )}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <div
              role="tablist"
              aria-label={tx("SOUL 视图模式", "SOUL view mode")}
              className="inline-flex rounded-lg border border-border bg-muted/40 p-0.5"
            >
              <button
                type="button"
                role="tab"
                data-soul-subview="pipeline"
                aria-selected={subView === "pipeline"}
                onClick={() => setSubView("pipeline")}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                  subView === "pipeline"
                    ? "bg-background text-foreground shadow-sm"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                <Layers className="h-3.5 w-3.5" aria-hidden="true" />
                {tx("组装流水线", "Pipeline")}
              </button>
              <button
                type="button"
                role="tab"
                data-soul-subview="markdown"
                aria-selected={subView === "markdown"}
                onClick={() => setSubView("markdown")}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                  subView === "markdown"
                    ? "bg-background text-foreground shadow-sm"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                <FileCode2 className="h-3.5 w-3.5" aria-hidden="true" />
                SOUL.md
              </button>
            </div>

            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={loading}
              aria-label={tx("刷新组装视图", "Refresh assembly")}
              onClick={() => void load()}
              className="h-7 w-7 p-0"
            >
              <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} aria-hidden="true" />
            </Button>
          </div>
        </div>

        {/* Audience Selector */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-3">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] font-medium text-muted-foreground">
              {tx("会话受众视角：", "Session audience:")}
            </span>
            {audiences.map((item) => {
              const active = audience === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  data-soul-audience={item.id}
                  aria-pressed={active}
                  onClick={() => setAudience(item.id)}
                  className={cn(
                    "rounded-md border px-2.5 py-1 pointer-coarse:min-h-11 text-xs font-medium transition-colors",
                    active
                      ? "border-primary/40 bg-primary/15 text-foreground"
                      : "border-border bg-background text-muted-foreground hover:bg-muted/60 hover:text-foreground",
                  )}
                >
                  {tx(item.zh, item.en)}
                </button>
              );
            })}
          </div>

          {subView === "pipeline" && data && (
            <div className="flex items-center gap-1">
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => expandAll(true)}
                className="h-7 px-2 text-[11px]"
              >
                {tx("展开全部", "Expand all")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => expandAll(false)}
                className="h-7 px-2 text-[11px]"
              >
                {tx("折叠全部", "Collapse all")}
              </Button>
            </div>
          )}
        </div>

        {/* Profile warning if any */}
        {data?.employee.profile_warning && (
          <div className="flex items-center gap-2 rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>{data.employee.profile_warning}</span>
          </div>
        )}

        {/* Startup Context Budget Meter */}
        {budget && (
          <div data-soul-budget="" className="space-y-2 rounded-lg border border-border/80 bg-muted/25 p-3">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium text-foreground">
                  {tx("启始上下文占用", "Initial Context Budget")}
                </span>
                <span className="font-mono text-muted-foreground">
                  {budget.total_initial_chars.toLocaleString()} {tx("字符", "chars")} · ~
                  {budget.estimated_tokens.toLocaleString()} tokens
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {budget.needs_prompt_diet ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={onOpenPromptDiet}
                    className="h-6 gap-1 border-warning/40 bg-warning/10 px-2 text-[11px] text-warning hover:bg-warning/20"
                  >
                    <Scissors className="h-3 w-3" aria-hidden="true" />
                    {tx(
                      `SOUL 偏长 (${budget.core_soul_chars}/${budget.recommended_soul_max_chars}) · 去瘦身`,
                      `SOUL heavy (${budget.core_soul_chars}/${budget.recommended_soul_max_chars}) · Prompt Diet`,
                    )}
                  </Button>
                ) : data.employee.builtin && budget.core_soul_chars > budget.recommended_soul_max_chars ? (
                  <Badge variant="outline" className="text-[10px] text-muted-foreground">
                    {tx(
                      `系统核心提示词 (${budget.core_soul_chars} 字符)`,
                      `Core role prompt (${budget.core_soul_chars} chars)`,
                    )}
                  </Badge>
                ) : (
                  <Badge variant="outline" className="border-success/30 bg-success/15 text-[10px] text-success">
                    {tx(
                      `SOUL 精简健康 (${budget.core_soul_chars}/${budget.recommended_soul_max_chars} 字符)`,
                      `SOUL lean (${budget.core_soul_chars}/${budget.recommended_soul_max_chars} chars)`,
                    )}
                  </Badge>
                )}
              </div>
            </div>

            <div className="flex h-2 w-full overflow-hidden rounded-full bg-muted">
              {budget.system_prompt_chars > 0 && (
                <div
                  style={{ flexGrow: budget.system_prompt_chars, flexBasis: 0 }}
                  className="min-w-1 bg-primary"
                  title={`${tx("System Prompt", "System Prompt")}: ${budget.system_prompt_chars}`}
                />
              )}
              {budget.initial_turn_context_chars > 0 && (
                <div
                  style={{ flexGrow: budget.initial_turn_context_chars, flexBasis: 0 }}
                  className="min-w-1 bg-success"
                  title={`${tx("首轮环境与人设", "Turn-1 State & Persona")}: ${budget.initial_turn_context_chars}`}
                />
              )}
              {budget.triggered_playbooks_chars > 0 && (
                <div
                  style={{ flexGrow: budget.triggered_playbooks_chars, flexBasis: 0 }}
                  className="min-w-1 bg-warning"
                  title={`${tx("已触发 Playbooks", "Triggered Playbooks")}: ${budget.triggered_playbooks_chars}`}
                />
              )}
            </div>

            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
              <span className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-primary" aria-hidden="true" />
                {tx("System Prompt", "System Prompt")}:{" "}
                <strong className="font-mono text-foreground">{budget.system_prompt_chars}</strong>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-success" aria-hidden="true" />
                {tx("首轮环境与人设", "Turn-1 State & Persona")}:{" "}
                <strong className="font-mono text-foreground">{budget.initial_turn_context_chars}</strong>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-warning" aria-hidden="true" />
                {tx("已触发 Playbooks", "Triggered Playbooks")}:{" "}
                <strong className="font-mono text-foreground">{budget.triggered_playbooks_chars}</strong>
              </span>
            </div>
          </div>
        )}

        {/* First-Message On-Demand Playbook Simulator */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            setSubmittedSample(sampleDraft.trim());
          }}
          className="flex flex-wrap items-center gap-2"
        >
          <div className="relative min-w-[14rem] flex-1">
            <Input
              data-soul-sample-input=""
              value={sampleDraft}
              onChange={(e) => setSampleDraft(e.target.value)}
              placeholder={tx(
                "输入首轮测试消息（例如：帮我 review MR 或排查线上告警），模拟按需 Playbook 注入…",
                "Enter a sample first user message to simulate on-demand Playbook injection…",
              )}
              className="h-8 pr-7 text-xs"
            />
            {(sampleDraft || submittedSample) && (
              <button
                type="button"
                aria-label={tx("清空模拟消息", "Clear simulation")}
                onClick={() => {
                  setSampleDraft("");
                  setSubmittedSample("");
                }}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            )}
          </div>
          <Button type="submit" size="sm" variant="outline" disabled={loading} className="h-8 gap-1 text-xs">
            <Play className="h-3 w-3" aria-hidden="true" />
            {tx("模拟首轮触发", "Simulate Turn-1")}
          </Button>
        </form>

        {submittedSample && data && (
          <div
            data-soul-simulation-result=""
            className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-background px-3 py-2 text-xs"
          >
            <span className="text-muted-foreground">{tx("模拟结果：", "Simulation:")}</span>
            {data.matched_playbooks.length > 0 ? (
              <>
                <span className="text-foreground">
                  {tx(
                    `命中 ${data.matched_playbooks.length} 份按需手册：`,
                    `Matched ${data.matched_playbooks.length} Playbook(s):`,
                  )}
                </span>
                {data.matched_playbooks.map((m) => (
                  <Badge key={m.playbook.slug} variant="default" className="gap-1 font-mono text-[10px]">
                    {m.playbook.slug}
                    <span className="text-muted-foreground">
                      ({m.matched_keywords.join(", ") || `score=${m.score}`})
                    </span>
                  </Badge>
                ))}
              </>
            ) : (
              <span className="text-muted-foreground">
                {tx(
                  "未命中任何启用的 Playbook（启始提示词保持 0 冗余）。",
                  "No enabled Playbook matched (startup context stays lean with 0 extra chars).",
                )}
              </span>
            )}
          </div>
        )}
      </Card>

      {error && (
        <Card className="border-destructive/30 bg-destructive/10 p-4 text-xs text-destructive" role="alert">
          <div className="flex items-center justify-between gap-2">
            <span>{error}</span>
            <div className="flex items-center gap-1">
              <Button type="button" size="sm" variant="outline" onClick={() => void load()}>
                {tx("重试", "Retry")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-label={tx("关闭错误提示", "Dismiss error")}
                onClick={() => setError("")}
                className="h-7 w-7 p-0 text-destructive"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </Card>
      )}

      {loading && !data ? (
        <div className="flex h-36 items-center justify-center">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={tx("加载中", "Loading")} />
        </div>
      ) : null}

      {/* Sub-view 1: 8-Layer Prompt Assembly Pipeline */}
      {data && subView === "pipeline" && (
        <div data-soul-pipeline="" className="space-y-2.5">
          {data.layers.map((layer) => {
            const expanded = Boolean(expandedLayers[layer.layer_id]);
            const badge = statusBadgeMeta(layer.status, tx);
            const reasonText =
              locale === "en"
                ? layer.status_reason_en || layer.status_reason
                : layer.status_reason_zh || layer.status_reason;
            const sharePct =
              data.budget.total_initial_chars > 0 && layer.chars > 0
                ? Math.max(1, Math.round((layer.chars / data.budget.total_initial_chars) * 100))
                : 0;
            return (
              <Card
                key={layer.layer_id}
                data-soul-layer={layer.layer_id}
                data-layer-status={layer.status}
                className="overflow-hidden border-border/80"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5">
                  <button
                    type="button"
                    onClick={() => toggleLayer(layer.layer_id)}
                    aria-expanded={expanded}
                    className="flex min-w-0 flex-1 items-center gap-2 text-left"
                  >
                    {expanded ? (
                      <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                    ) : (
                      <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                    )}
                    <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-muted font-mono text-[10px] font-semibold text-foreground">
                      {layer.order}
                    </span>
                    <span className="truncate text-xs font-semibold text-foreground">
                      {locale === "en" ? layer.title_en : layer.title_zh}
                    </span>
                    <Badge variant="outline" className={cn("h-5 px-1.5 text-[10px]", badge.className)}>
                      {badge.label}
                    </Badge>
                    <Badge variant="outline" className="hidden h-5 px-1.5 text-[10px] text-muted-foreground sm:inline-flex">
                      {envelopeLabel(layer.envelope, tx)}
                    </Badge>
                  </button>

                  <div className="flex shrink-0 items-center gap-2">
                    <span className="font-mono text-[11px] text-muted-foreground">
                      {layer.chars.toLocaleString()} {tx("字符", "ch")}
                      {sharePct > 0 ? ` (${sharePct}%)` : ""}
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      data-soul-edit-layer={layer.layer_id}
                      onClick={() => onJumpToConfig(layer.edit_target)}
                      className="h-6 gap-1 px-2 text-[11px] text-primary hover:bg-primary/10"
                    >
                      {tx("去配置", "Edit")}
                      <ArrowUpRight className="h-3 w-3" aria-hidden="true" />
                    </Button>
                  </div>
                </div>

                <div className="border-t border-border/50 bg-muted/15 px-3.5 py-1.5 text-[11px] text-muted-foreground">
                  <span className="font-mono text-[10px] text-foreground/80">{layer.source}</span>
                  {reasonText ? <span> · {reasonText}</span> : null}
                </div>

                {expanded && (
                  <div className="border-t border-border/60 bg-background p-3">
                    {layer.content ? (
                      <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border/70 bg-muted/30 p-3 font-mono text-[11px] leading-relaxed text-foreground">
                        {layer.content}
                      </pre>
                    ) : (
                      <p className="text-xs italic text-muted-foreground">
                        {tx("此层当前无注入文本。", "No text injected by this layer in the current audience.")}
                      </p>
                    )}
                  </div>
                )}
              </Card>
            );
          })}
        </div>
      )}

      {/* Sub-view 2: Synthesized SOUL.md Document */}
      {data && subView === "markdown" && (
        <Card data-soul-markdown-view="" className="space-y-3 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 pb-3">
            <div className="flex items-center gap-2">
              <FileCode2 className="h-4 w-4 text-primary" aria-hidden="true" />
              <span className="font-mono text-xs font-semibold text-foreground">
                {data.employee.manager_id}-SOUL.md
              </span>
              <Badge variant="outline" className="font-mono text-[10px]">
                {data.soul_markdown.length.toLocaleString()} {tx("字符", "chars")}
              </Badge>
            </div>
            <div className="flex items-center gap-1.5">
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => void handleCopyMarkdown()}
                className="h-7 gap-1 text-xs"
              >
                {copied ? <Check className="h-3.5 w-3.5 text-success" /> : <Copy className="h-3.5 w-3.5" />}
                {copied ? tx("已复制", "Copied") : tx("复制 SOUL.md", "Copy SOUL.md")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={handleDownloadMarkdown}
                className="h-7 gap-1 text-xs"
              >
                <Download className="h-3.5 w-3.5" aria-hidden="true" />
                {tx("导出 .md", "Export .md")}
              </Button>
            </div>
          </div>

          <pre className="max-h-[36rem] overflow-auto whitespace-pre-wrap break-words rounded-lg border border-border bg-muted/25 p-4 font-mono text-xs leading-relaxed text-foreground">
            {data.soul_markdown}
          </pre>
        </Card>
      )}
    </div>
  );
}
