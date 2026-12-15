import { useState } from "react";
import { AlertTriangle, EyeOff, X } from "lucide-react";
import { type SelfCheck } from "@/lib/api";
import { useStartupChecks } from "@/lib/use-startup-checks";

/** The checks of the runtimes' own logins Agent Profiles may use. */
const LOGIN_CHECKS = ["codex_login", "coco_login", "grok_login", "cursor_login", "agy_login", "ttadk"];

const DISMISSED_STORAGE_KEY = "looper.check_banner.dismissed";
const MAX_STORED_DISMISSALS = 100;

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

function ensurePeriod(text: string): string {
  const trimmed = text.trim();
  if (!trimmed) return "";
  return /[.!?。]$/.test(trimmed) ? trimmed : `${trimmed}.`;
}

function renderGuidance(c: SelfCheck) {
  const fixText = c.fix?.trim() ?? "";
  if (c.id.startsWith("channel_down:")) {
    return fixText ? <>To fix: {fixText}</> : null;
  }
  if (LOGIN_CHECKS.includes(c.id)) {
    return (
      <>
        Agent Profiles with the {c.label} cannot run until this is fixed.
        {fixText ? ` To fix: ${ensurePeriod(fixText)}` : ""}
      </>
    );
  }
  if (c.id === "process_confinement") {
    return (
      <>
        The host cannot enforce process confinement. To fix: run{" "}
        <code className="font-mono text-xs">looper doctor</code>.
      </>
    );
  }
  if (fixText) {
    return (
      <>
        Agents cannot run until this is fixed. To fix: {fixText.replace(/\.+$/, "")}; then restart{" "}
        <code className="font-mono text-xs">looper serve</code>.
      </>
    );
  }
  return (
    <>
      Agents cannot run until this is fixed. Restart{" "}
      <code className="font-mono text-xs">looper serve</code> after fixing.
    </>
  );
}

/** Says, on every page, when the server started without the Claude Code CLI or its login, or when a runtime
 * login or launcher an Agent Profile uses cannot run, or a channel has a sustained outage. Individual alerts can
 * be dismissed and expanded back cleanly. */
export function ClaudeCheckBanner() {
  const problems = (useStartupChecks(30_000) ?? []).filter(shown);
  const [dismissed, setDismissed] = useState<Set<string>>(readDismissed);

  if (problems.length === 0) return null;

  const visibleProblems = problems.filter((c) => !dismissed.has(alertFingerprint(c)));
  const hiddenProblems = problems.filter((c) => dismissed.has(alertFingerprint(c)));

  const dismissOne = (c: SelfCheck) => {
    setDismissed((prev) => {
      const next = new Set(prev);
      next.add(alertFingerprint(c));
      writeDismissed(next);
      return next;
    });
  };

  const dismissAll = () => {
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

  const collapsedBar = hiddenProblems.length > 0 && (
    <div
      role="status"
      className="flex shrink-0 items-center border-b border-border bg-muted/40 px-4 py-1 text-xs text-muted-foreground"
    >
      <button
        type="button"
        onClick={restoreAll}
        aria-label="展开已隐藏的系统提示"
        className="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring motion-reduce:transition-none"
      >
        <AlertTriangle className="h-3 w-3 shrink-0 text-warning" aria-hidden="true" />
        <span>已隐藏 {hiddenProblems.length} 条系统提示 · 展开</span>
      </button>
    </div>
  );

  if (visibleProblems.length === 0) {
    return collapsedBar;
  }

  return (
    <div className="shrink-0">
      <div role="alert" className="space-y-1.5 border-b border-destructive/40 bg-destructive/10 px-4 py-2 text-sm">
        {visibleProblems.length > 1 && (
          <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
            <span>{visibleProblems.length} 条系统告警</span>
            <button
              type="button"
              onClick={dismissAll}
              aria-label="隐藏全部告警"
              title="隐藏全部告警"
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-xs text-muted-foreground transition-colors hover:bg-destructive/15 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring motion-reduce:transition-none"
            >
              <EyeOff className="h-3.5 w-3.5" aria-hidden="true" />
              <span>全部隐藏</span>
            </button>
          </div>
        )}
        {visibleProblems.map((c) => {
          const guidance = renderGuidance(c);
          return (
            <p key={c.id} className="flex items-start gap-2">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" aria-hidden="true" />
              <span className="min-w-0 flex-1">
                <span className="font-medium text-destructive">
                  {c.label}: {ensurePeriod(c.detail)}
                </span>
                {guidance ? <>{" "}{guidance}</> : null}
              </span>
              <button
                type="button"
                onClick={() => dismissOne(c)}
                aria-label="关闭告警"
                title="关闭此提示"
                className="-mr-1 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-destructive/15 hover:text-destructive focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:h-11 pointer-coarse:w-11 motion-reduce:transition-none"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </p>
          );
        })}
      </div>
      {collapsedBar}
    </div>
  );
}
