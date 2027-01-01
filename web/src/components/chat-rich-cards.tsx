import { useState } from "react";
import {
  AlertTriangle,
  Bot,
  Check,
  CheckCircle2,
  Copy,
  FileCode2,
  GitBranch,
  Layers,
  Loader2,
  Send,
  Sparkles,
  TestTube2,
  XCircle,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/* -------------------------------------------------------------------------- */
/* 1. Structured Multi-Choice Needs You Decision Card                         */
/* -------------------------------------------------------------------------- */

export interface ChatDecisionOption {
  key: string;
  label: string;
  description?: string;
  recommended?: boolean;
}

export interface ChatNeedsYouDecisionCardProps {
  id: string;
  title: string;
  summary?: string;
  multiSelect?: boolean;
  options: ChatDecisionOption[];
  allowNote?: boolean;
  submitting?: boolean;
  resolvedLabel?: string | null;
  error?: string | null;
  onSubmit: (selection: { selectedKeys: string[]; note?: string }) => void | Promise<void>;
  className?: string;
}

export function ChatNeedsYouDecisionCard({
  id,
  title,
  summary,
  multiSelect = false,
  options,
  allowNote = true,
  submitting = false,
  resolvedLabel = null,
  error = null,
  onSubmit,
  className,
}: ChatNeedsYouDecisionCardProps) {
  const { tx } = useWorkLocale();
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const [note, setNote] = useState("");

  const recommended = options.find((opt) => opt.recommended);

  const toggleKey = (key: string) => {
    if (submitting || resolvedLabel) return;
    setSelectedKeys((prev) => {
      if (multiSelect) {
        return prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key];
      }
      return prev[0] === key ? [] : [key];
    });
  };

  const canSubmit = !submitting && !resolvedLabel && (selectedKeys.length > 0 || note.trim().length > 0);

  return (
    <article
      data-chat-decision-card={id}
      className={cn(
        "rounded-xl border border-warning/40 bg-card/85 p-3.5 text-xs shadow-xs",
        className,
      )}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <Badge variant="warning" className="text-[10px]">
              {tx("待你决策", "Needs You")}
            </Badge>
            {multiSelect && (
              <Badge variant="outline" className="text-[10px]">
                {tx("可多选", "Multi-select")}
              </Badge>
            )}
          </div>
          <h4 className="mt-1.5 text-sm font-semibold text-foreground">{title}</h4>
          {summary && <p className="mt-0.5 text-xs leading-relaxed text-muted-foreground">{summary}</p>}
        </div>
        {resolvedLabel && (
          <Badge variant="success" className="gap-1 text-[10px]">
            <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
            <span>{resolvedLabel}</span>
          </Badge>
        )}
      </div>

      <div className="mt-3 space-y-1.5" role={multiSelect ? "group" : "radiogroup"} aria-label={title}>
        {options.map((opt) => {
          const active = selectedKeys.includes(opt.key);
          return (
            <button
              key={opt.key}
              type="button"
              data-decision-option={opt.key}
              aria-pressed={active}
              disabled={submitting || Boolean(resolvedLabel)}
              onClick={() => toggleKey(opt.key)}
              className={cn(
                "flex w-full items-start gap-2 rounded-lg border px-2.5 py-2 text-left transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-60 pointer-coarse:min-h-11",
                active
                  ? "border-primary bg-primary/10 text-foreground"
                  : opt.recommended
                    ? "border-warning/40 bg-background/80 text-foreground hover:border-primary/60"
                    : "border-border/80 bg-background/60 text-foreground hover:bg-accent/50",
              )}
            >
              <span
                className={cn(
                  "mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border text-[10px]",
                  active
                    ? "border-primary bg-primary text-primary-foreground"
                    : "border-border bg-background",
                )}
              >
                {active && <Check className="h-2.5 w-2.5" aria-hidden="true" />}
              </span>
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-center gap-1.5 font-medium">
                  <span>{opt.label}</span>
                  {opt.recommended && (
                    <Badge variant="secondary" className="gap-0.5 text-[10px] text-primary">
                      <Sparkles className="h-2.5 w-2.5" aria-hidden="true" />
                      {tx("推荐", "Recommended")}
                    </Badge>
                  )}
                </span>
                {opt.description && (
                  <span className="mt-0.5 block text-[11px] text-muted-foreground">{opt.description}</span>
                )}
              </span>
            </button>
          );
        })}
      </div>

      {allowNote && !resolvedLabel && (
        <div className="mt-2.5">
          <Input
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder={tx("补充说明（可选）…", "Optional note…")}
            disabled={submitting}
            className="h-8 text-xs"
          />
        </div>
      )}

      {error && (
        <p role="alert" className="mt-2 flex items-center gap-1 text-[11px] text-destructive">
          <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </p>
      )}

      {!resolvedLabel && (
        <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
          {recommended && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-decision-accept-recommended=""
              disabled={submitting}
              onClick={() => void onSubmit({ selectedKeys: [recommended.key] })}
              className="h-7 gap-1 text-xs"
            >
              <Sparkles className="h-3 w-3 text-primary" aria-hidden="true" />
              <span>{tx("采纳推荐项", "Accept Recommended")}</span>
            </Button>
          )}
          <Button
            type="button"
            size="sm"
            data-decision-submit=""
            disabled={!canSubmit}
            onClick={() => void onSubmit({ selectedKeys, note: note.trim() || undefined })}
            className="h-7 gap-1 text-xs"
          >
            {submitting ? <Loader2 className="h-3 w-3 animate-spin" /> : <Send className="h-3 w-3" />}
            <span>{tx("提交决策", "Submit Decision")}</span>
          </Button>
        </div>
      )}
    </article>
  );
}

/* -------------------------------------------------------------------------- */
/* 2. Standardized Inline Visuals Template Cards                              */
/* -------------------------------------------------------------------------- */

export type ChatInlineVisualTemplate =
  | {
      kind: "diff_summary";
      title: string;
      branch?: string;
      filesChanged: number;
      additions: number;
      deletions: number;
      highlights?: string[];
      onOpenDiff?: () => void;
    }
  | {
      kind: "test_results";
      title: string;
      passed: number;
      failed: number;
      skipped?: number;
      durationLabel?: string;
      failures?: string[];
    }
  | {
      kind: "architecture_preview";
      title: string;
      diagram: string;
      caption?: string;
    };

export function ChatInlineVisualTemplateCard({
  template,
  className,
}: {
  template: ChatInlineVisualTemplate;
  className?: string;
}) {
  const { tx } = useWorkLocale();
  const [copied, setCopied] = useState(false);

  if (template.kind === "diff_summary") {
    const total = Math.max(1, template.additions + template.deletions);
    const addPct = Math.round((template.additions / total) * 100);
    return (
      <div
        data-chat-visual-template="diff_summary"
        className={cn("rounded-xl border border-border/80 bg-card/75 p-3 text-xs", className)}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 font-medium text-foreground">
            <FileCode2 className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
            <span>{template.title}</span>
          </div>
          <div className="flex items-center gap-1.5 font-mono text-[11px] tabular-nums">
            {template.branch && (
              <Badge variant="outline" className="gap-1 text-[10px]">
                <GitBranch className="h-2.5 w-2.5" aria-hidden="true" />
                {template.branch}
              </Badge>
            )}
            <span className="text-muted-foreground">
              {tx(`${template.filesChanged} 文件`, `${template.filesChanged} files`)}
            </span>
            <span className="text-success">+{template.additions}</span>
            <span className="text-destructive">-{template.deletions}</span>
          </div>
        </div>
        <div className="mt-2 flex h-1.5 w-full overflow-hidden rounded-full bg-destructive/40">
          <div style={{ width: `${addPct}%` }} className="h-full bg-success" />
        </div>
        {template.highlights && template.highlights.length > 0 && (
          <ul className="mt-2 space-y-0.5 font-mono text-[11px] text-muted-foreground">
            {template.highlights.slice(0, 5).map((path) => (
              <li key={path} className="truncate">{path}</li>
            ))}
          </ul>
        )}
        {template.onOpenDiff && (
          <div className="mt-2 flex justify-end">
            <Button type="button" variant="outline" size="sm" onClick={template.onOpenDiff} className="h-6 text-[11px]">
              {tx("在 Live Diff 中查看", "Open in Live Diff")}
            </Button>
          </div>
        )}
      </div>
    );
  }

  if (template.kind === "test_results") {
    const skipped = template.skipped ?? 0;
    const total = Math.max(1, template.passed + template.failed + skipped);
    const passPct = Math.round((template.passed / total) * 100);
    return (
      <div
        data-chat-visual-template="test_results"
        className={cn("rounded-xl border border-border/80 bg-card/75 p-3 text-xs", className)}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 font-medium text-foreground">
            <TestTube2 className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
            <span>{template.title}</span>
          </div>
          <div className="flex items-center gap-1.5 font-mono text-[11px] tabular-nums">
            <Badge variant={template.failed === 0 ? "success" : "destructive"} className="text-[10px]">
              {passPct}% ({template.passed}/{total})
            </Badge>
            {template.durationLabel && (
              <span className="text-muted-foreground">{template.durationLabel}</span>
            )}
          </div>
        </div>
        <div className="mt-2 flex h-1.5 w-full overflow-hidden rounded-full bg-muted">
          <div style={{ width: `${(template.passed / total) * 100}%` }} className="h-full bg-success" />
          {template.failed > 0 && (
            <div style={{ width: `${(template.failed / total) * 100}%` }} className="h-full bg-destructive" />
          )}
        </div>
        {template.failures && template.failures.length > 0 && (
          <ul className="mt-2 space-y-1">
            {template.failures.slice(0, 4).map((f) => (
              <li key={f} className="flex items-start gap-1 text-[11px] text-destructive">
                <XCircle className="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
                <span className="break-all font-mono">{f}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  }

  return (
    <div
      data-chat-visual-template="architecture_preview"
      className={cn("rounded-xl border border-border/80 bg-card/75 p-3 text-xs", className)}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-medium text-foreground">
          <Layers className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span>{template.title}</span>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(template.diagram);
              setCopied(true);
              window.setTimeout(() => setCopied(false), 1500);
            } catch {
              // Ignore clipboard restrictions.
            }
          }}
          className="h-6 gap-1 px-1.5 text-[10px]"
        >
          {copied ? <Check className="h-3 w-3 text-success" /> : <Copy className="h-3 w-3" />}
          <span>{copied ? tx("已复制", "Copied") : tx("复制源码", "Copy")}</span>
        </Button>
      </div>
      <pre className="mt-2 max-h-48 overflow-auto rounded-md border border-border/60 bg-background p-2 font-mono text-[11px] text-foreground">
        {template.diagram}
      </pre>
      {template.caption && (
        <p className="mt-1.5 text-[11px] text-muted-foreground">{template.caption}</p>
      )}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* 3. Cross-Bot Collaboration Progress Card                                   */
/* -------------------------------------------------------------------------- */

export interface CrossBotParticipant {
  botId: string;
  label: string;
  role?: string;
  status: "completed" | "working" | "waiting" | "failed" | "queued";
  summary?: string;
}

export interface ChatCrossBotCollabCardProps {
  title: string;
  currentOwner?: string;
  progressPct: number;
  participants: CrossBotParticipant[];
  className?: string;
}

export function ChatCrossBotCollabCard({
  title,
  currentOwner,
  progressPct,
  participants,
  className,
}: ChatCrossBotCollabCardProps) {
  const { tx } = useWorkLocale();
  const clamped = Math.max(0, Math.min(100, Math.round(progressPct)));

  return (
    <div
      data-chat-collab-card=""
      className={cn("rounded-xl border border-border/80 bg-card/75 p-3 text-xs", className)}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-medium text-foreground">
          <Bot className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
          <span>{title}</span>
        </div>
        <div className="flex items-center gap-1.5">
          {currentOwner && (
            <Badge variant="outline" className="text-[10px]">
              {tx(`当前负责: ${currentOwner}`, `Owner: ${currentOwner}`)}
            </Badge>
          )}
          <span className="font-mono text-[11px] font-semibold tabular-nums text-primary">{clamped}%</span>
        </div>
      </div>

      <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-muted">
        <div
          style={{ width: `${clamped}%` }}
          className="h-full rounded-full bg-primary transition-all duration-200"
        />
      </div>

      <div className="mt-2.5 flex flex-wrap gap-1.5">
        {participants.map((p) => {
          const variant =
            p.status === "completed"
              ? "success"
              : p.status === "failed"
                ? "destructive"
                : p.status === "working"
                  ? "default"
                  : p.status === "waiting"
                    ? "warning"
                    : "outline";
          return (
            <Badge
              key={p.botId}
              variant={variant}
              title={p.summary || p.role || p.label}
              className="gap-1 text-[10px]"
            >
              <span>{p.label}</span>
              <span className="opacity-75">· {p.status}</span>
            </Badge>
          );
        })}
      </div>
    </div>
  );
}
