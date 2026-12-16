import { useState } from "react";
import { AlertTriangle, ArrowUpRight, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { type SelfCheck } from "@/lib/api";
import { useWorkLocale } from "@/lib/i18n";
import { useStartupChecks } from "@/lib/use-startup-checks";

/** The checks of the runtimes' own logins Agent Profiles may use. */
const LOGIN_CHECKS = ["codex_login", "coco_login", "grok_login", "cursor_login", "agy_login", "ttadk"];

const DISMISSED_STORAGE_KEY = "looper.check_banner.dismissed";
const MAX_STORED_DISMISSALS = 100;
const INCIDENTS_HREF = "#work/view/incidents";

const shown = (c: SelfCheck) =>
  (c.id.startsWith("claude_") || c.id.startsWith("channel_down:") || LOGIN_CHECKS.includes(c.id)
    || c.id === "process_confinement") && c.status === "fail";

/** Stable fingerprint so an alert whose status or detail changes later re-surfaces automatically. */
function alertFingerprint(c: SelfCheck): string {
  return `${c.id}:${c.status}:${c.detail}`;
}

function readDismissed(): Set<string> {
  try {
    const raw = window.localStorage.getItem(DISMISSED_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.filter((item): item is string => typeof item === "string"));
  } catch {
    return new Set();
  }
}

function writeDismissed(keys: Set<string>): void {
  try {
    const list = [...keys].slice(-MAX_STORED_DISMISSALS);
    if (list.length === 0) {
      window.localStorage.removeItem(DISMISSED_STORAGE_KEY);
    } else {
      window.localStorage.setItem(DISMISSED_STORAGE_KEY, JSON.stringify(list));
    }
  } catch {
    // Storage unavailable (private mode or quota): keep the in-memory dismissal for this session.
  }
}

function conciseHeadline(c: SelfCheck): string {
  const detail = c.detail.replace(/\s+/g, " ").trim();
  if (!detail) return c.label;
  return `${c.label}: ${detail}`;
}

/**
 * Single-line compact top alert bar for failing startup/runtime/channel checks.
 * Full details, remediation steps, and history live in `#work/view/incidents`.
 */
export function ClaudeCheckBanner() {
  const { tx } = useWorkLocale();
  const problems = (useStartupChecks(30_000) ?? []).filter(shown);
  const [dismissed, setDismissed] = useState<Set<string>>(readDismissed);

  if (problems.length === 0) return null;

  const visibleProblems = problems.filter((c) => !dismissed.has(alertFingerprint(c)));
  const hiddenProblems = problems.filter((c) => dismissed.has(alertFingerprint(c)));

  const dismissVisible = () => {
    setDismissed((prev) => {
      const next = new Set(prev);
      for (const c of visibleProblems) next.add(alertFingerprint(c));
      writeDismissed(next);
      return next;
    });
  };

  const restoreAll = () => {
    setDismissed((prev) => {
      const next = new Set(prev);
      for (const c of hiddenProblems) next.delete(alertFingerprint(c));
      writeDismissed(next);
      return next;
    });
  };

  if (visibleProblems.length === 0) {
    return (
      <div
        role="status"
        className="flex h-8 shrink-0 items-center justify-between gap-2 border-b border-border bg-muted/40 px-3 text-xs text-muted-foreground"
      >
        <button
          type="button"
          onClick={restoreAll}
          aria-label={tx("展开已隐藏的系统提示", "Expand hidden system alerts")}
          className="inline-flex min-w-0 items-center gap-1.5 truncate rounded-full px-2 py-0.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring motion-reduce:transition-none"
        >
          <AlertTriangle className="h-3 w-3 shrink-0 text-warning" aria-hidden="true" />
          <span className="truncate">
            {tx(`已隐藏 ${hiddenProblems.length} 条系统提示 · 展开`, `${hiddenProblems.length} hidden alerts · Expand`)}
          </span>
        </button>
        <a
          href={INCIDENTS_HREF}
          className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded px-1.5 py-0.5 text-xs font-medium text-primary hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <span>{tx("故障台账", "Incidents")}</span>
          <ArrowUpRight className="h-3 w-3" aria-hidden="true" />
        </a>
      </div>
    );
  }

  const primary = visibleProblems[0];
  const headline = conciseHeadline(primary);
  const totalCount = problems.length;
  const extraVisible = visibleProblems.length - 1;

  return (
    <div
      role="alert"
      data-compact-alert-bar="true"
      className="flex h-9 shrink-0 items-center gap-2 border-b border-destructive/40 bg-destructive/10 px-3 text-xs"
    >
      <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-destructive" aria-hidden="true" />
      <p className="min-w-0 flex-1 truncate font-medium text-destructive" title={headline}>
        {headline}
      </p>
      <Badge
        variant="destructive"
        aria-label={tx(`${totalCount} 项活跃故障`, `${totalCount} active incidents`)}
        className="shrink-0 whitespace-nowrap tabular-nums"
      >
        {extraVisible > 0
          ? tx(`共 ${totalCount} 项`, `${totalCount} active`)
          : tx(`${totalCount} 项`, `${totalCount}`)}
      </Badge>
      {hiddenProblems.length > 0 && (
        <button
          type="button"
          onClick={restoreAll}
          aria-label={tx("展开已隐藏的系统提示", "Expand hidden system alerts")}
          className="hidden shrink-0 whitespace-nowrap rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-destructive/15 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring sm:inline-flex motion-reduce:transition-none"
        >
          {tx(`+${hiddenProblems.length} 已隐藏`, `+${hiddenProblems.length} hidden`)}
        </button>
      )}
      <a
        href={INCIDENTS_HREF}
        className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md bg-destructive/15 px-2 py-0.5 font-medium text-destructive transition-colors hover:bg-destructive/25 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring motion-reduce:transition-none"
      >
        <span>{tx("查看故障台账", "View incidents")}</span>
        <ArrowUpRight className="h-3 w-3" aria-hidden="true" />
      </a>
      <button
        type="button"
        onClick={dismissVisible}
        aria-label={tx("收起告警栏", "Dismiss alert bar")}
        title={tx("收起此提示", "Dismiss alert bar")}
        className="-mr-1 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-destructive/15 hover:text-destructive focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-11 pointer-coarse:w-11 motion-reduce:transition-none"
      >
        <X className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    </div>
  );
}
